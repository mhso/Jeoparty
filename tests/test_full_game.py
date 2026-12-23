import asyncio
import math
import os
import random
from typing import Dict, List

import pytest
from playwright.async_api import Page
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from mhooge_flask.database import User, AuthToken, Base
from mhooge_flask.auth import get_hashed_password

from jeoparty.api.config import Config
from jeoparty.api.database import SQLiteDatabase, PostgresDatabase
from jeoparty.api.enums import Environment, PowerUpType, StageType
from jeoparty.api.orm.models import *
from tests.browser_context import ContextHandler, PRESENTER_USERNAME, PRESENTER_PASSWORD, PRESENTER_ACTION_KEY
from tests import create_contestant_data, create_game
from tests.config import PRESENTER_USER_ID

async def wait_for_disconnected_contestant(context: ContextHandler):
    contestants = await context.presenter_page.query_selector_all(".footer-contestant-entry")
    disconnected_contestants = []
    for contestant_wrapper in contestants:
        disconnected_img = await contestant_wrapper.query_selector(".footer-contestant-entry-disconnected")
        if disconnected_img is not None:
            disconnected_contestants.append(disconnected_img)

    print("Anyone discconected?", disconnected_contestants != [])

    if disconnected_contestants == []:
        return

    print("Waiting for contestant to reconnect...")
    # If someone has disconnected, wait for them to reconnect or to time out
    for disconnected_img in disconnected_contestants:
        await disconnected_img.wait_for_element_state("hidden", timeout=60000)

async def handle_selection_page(context: ContextHandler, game_data: Game):
    # Choose random question from the ones remaining
    unused_questions = [question for question in game_data.get_questions_for_round() if not question.used]
    active_question = random.choice(unused_questions)
    category_name = active_question.question.category.name

    await wait_for_disconnected_contestant(context)

    category_wrappers = await context.presenter_page.query_selector_all(".selection-category-entry")
    for category_wrapper in category_wrappers:
        header = await category_wrapper.query_selector(".selection-category-header > span")
        if (await header.text_content()).strip() == category_name:
            question_elements = await category_wrapper.query_selector_all(".selection-question-box")
            for question_elem in question_elements:
                if (await question_elem.text_content()).strip() == str(active_question.question.value):
                    assert not await question_elem.evaluate("(e) => e.classList.contains('inactive')"), "Question is already used"
                    async with context.presenter_page.expect_navigation():
                        await question_elem.click()

                    return

    question_desc = f"{active_question.question.category.name} for {active_question.question.value}"
    assert False, f"Could not find active question in selection: {question_desc}"

async def answer_question(context, contestant, question, guessed_choices):
    # Answer correctly or wrong randomly
    if question.question.extra and question.question.extra.get("choices"):
        remaining_choices = [choice for choice in question.question.extra["choices"] if choice not in guessed_choices]
        choice = random.choice(remaining_choices)
        guessed_choices.add(choice)
        correct = choice == question.question.answer
        print(f"Answering choice '{choice}'")
        await context.answer_question(contestant.contestant_id, choice=choice)
    else:
        key = random.randint(1, 2)
        print(f"Answering key '{key}'")
        correct = key == 1
        await context.answer_question(contestant.contestant_id, key=key)

    return correct

async def handle_question_page(context: ContextHandler, game_data: Game, locale: Dict[str, str]):
    active_question = game_data.get_active_question()
    active_contestant = game_data.get_contestant_with_turn()

    assert active_question is not None
    assert active_contestant is not None

    if active_question.question.extra and active_question.question.extra.get("choices"):
        assert active_question.question.answer in active_question.question.extra["choices"]

    await wait_for_disconnected_contestant(context)

    contestants_with_hijack = [
        contestant for contestant in game_data.game_contestants
        if not contestant.get_power(PowerUpType.HIJACK).used
    ]

    hijack_player = None
    if active_question.daily_double:
        # Make a random wager
        wager = random.randint(100, max(500 * game_data.round, active_contestant.score))
        await context.make_wager(active_contestant.contestant_id, wager)
        max_buzz_attempts = 1
    elif contestants_with_hijack != [] and random.random() < 0.15:
        # Have someone use hijack before the question is asked
        hijack_player = random.choice(contestants_with_hijack)
        await context.use_power_up(hijack_player.contestant_id, PowerUpType.HIJACK.value)
        await asyncio.sleep(2)

        max_buzz_attempts = 1
    else:
        max_buzz_attempts = game_data.max_contestants

    await context.show_question()

    if not hijack_player and not active_question.daily_double and contestants_with_hijack != [] and random.random() < 0.15:
        # Have someone hijack after the question is asked
        hijack_player = random.choice(contestants_with_hijack)

        # Sleep for a random amount of time
        await asyncio.sleep(random.random() * 3)

        await context.use_power_up(hijack_player.contestant_id, PowerUpType.HIJACK.value)
        await asyncio.sleep(2)

        max_buzz_attempts = 1

    video = await context.presenter_page.query_selector(".question-question-video")
    guessed_choices = set()
    players_buzzed = set()

    await asyncio.sleep(1)

    buzz_winner = None
    rewind_player = None
    correct = False
    for _ in range(max_buzz_attempts):
        if hijack_player:
            # Sleep for a random amount of time
            await asyncio.sleep(random.random() * 3)

            await context.hit_buzzer(hijack_player.contestant_id)
            buzz_winner = hijack_player
        elif active_question.daily_double:
            buzz_winner = active_contestant
        else:
            # Choose one or more random players to answer
            question = await context.presenter_page.query_selector(".question-question-header")
            min_val = 0 if video is None and await question.is_visible() else 1
            num_players = math.ceil(random.randint(min_val, game_data.max_contestants * 6) / 6)

            if num_players == 0: # No one buzzes in and time runs out
                await asyncio.sleep(active_question.question.category.buzz_time + 3)
                break

            print(f"Buzzing in with {num_players} players...")

            shuffled_players = [
                contestant for contestant in game_data.game_contestants
                if contestant.id not in players_buzzed
            ]
            random.shuffle(shuffled_players)
            players_buzzing = shuffled_players[:num_players]

            # Sleep for a random amount of time
            await asyncio.sleep(random.random() * 3)

            # Try to buzz in at the same time
            pending = (
                await asyncio.wait(
                    [
                        asyncio.create_task(context.hit_buzzer(contestant.contestant_id, False))
                        for contestant in players_buzzing
                    ],
                    timeout=15
                )
            )[1]

            assert len(pending) == 0

            buzz_winner = (await context.find_buzz_winner(game_data.game_contestants, locale))[0]

        players_buzzed.add(buzz_winner.id)

        await asyncio.sleep(1)

        # Randomly use freeze if available
        if not active_question.daily_double:
            freeze_power = buzz_winner.get_power(PowerUpType.FREEZE)
            if not freeze_power.used and random.random() < 0.25:
                # Sleep for a random amount of time
                await asyncio.sleep(random.random() * 2)
                print("Using freeze!")
                await context.use_power_up(buzz_winner.contestant_id, freeze_power.type.value)

        # Answer correctly or wrong randomly
        correct = await answer_question(context, buzz_winner, active_question, guessed_choices)

        await asyncio.sleep(1)

        # Sleep for a random amount of time
        await asyncio.sleep(random.random() * 3)

        # Randomly use rewind if available and answer again
        if not active_question.daily_double:
            rewind_power = buzz_winner.get_power(PowerUpType.REWIND)
            if not correct and not rewind_power.used and random.random() < 0.4:
                await context.use_power_up(buzz_winner.contestant_id, rewind_power.type.value)

                await asyncio.sleep(2)

                correct = await answer_question(context, buzz_winner, active_question, guessed_choices)
                await asyncio.sleep(2)

                rewind_player = buzz_winner

        if correct:
            break

    await asyncio.sleep(1)

    if buzz_winner is not None and not correct and not buzz_winner.get_power(PowerUpType.REWIND).used and buzz_winner is not rewind_player:
        print("Question over, but player has rewind.")
        await asyncio.sleep(5) # Wait for question to end

    async with context.presenter_page.expect_navigation():
        await context.presenter_page.press("body", PRESENTER_ACTION_KEY)

async def handle_finale_wager_page(context: ContextHandler, game_data: Game):
    # Wait for category to be revealed
    await context.presenter_page.press("body", PRESENTER_ACTION_KEY)
    await asyncio.sleep(4)

    wagers = []
    for contestant in game_data.game_contestants:
        # Get a random wager for each contestant
        if random.random() < 0.1:
            wager = 0
        else:
            wager = random.randint(1, max(1000, contestant.score))

        wagers.append((contestant, wager))

    # Make the wagers in parallel to stress-test
    pending = (
        await asyncio.wait(
            [
                asyncio.create_task(context.make_wager(contestant.contestant_id, wager))
                for contestant, wager in wagers
            ],
            timeout=10
        )
    )[1]

    assert len(pending) == 0

    await asyncio.sleep(1)

    # Go to finale question page
    async with context.presenter_page.expect_navigation():
        await context.presenter_page.press("body", PRESENTER_ACTION_KEY)    

async def handle_finale_question_page(context: ContextHandler, game_data: Game):
    assert game_data.round == game_data.regular_rounds + 1
    assert len(game_data.get_questions_for_round()) == 1

    await context.show_question()

    possible_answers = [
        "1", "two", "3", "4", "four", "none", "zero", "idk", "who cares?"
    ]

    answers = []
    for contestant in game_data.game_contestants:
        # Get a random answer for each contestant
        if contestant.finale_wager:
            answers.append((contestant, random.choice(possible_answers)))

    # Give the answers in parallel to stress-test
    pending = (
        await asyncio.wait(
            [
                asyncio.create_task(context.give_finale_answer(contestant.contestant_id, answer))
                for contestant, answer in answers
            ],
            timeout=10
        )
    )[1]

    assert len(pending) == 0

    await asyncio.sleep(2)

    # Finish the question and go to finale screen
    async with context.presenter_page.expect_navigation(timeout=5000):
        await context.presenter_page.press("body", PRESENTER_ACTION_KEY)

async def handle_finale_result_page(context: ContextHandler, game_data: Game):
    await context.presenter_page.press("body", PRESENTER_ACTION_KEY)

    await asyncio.sleep(0.5)

    for contestant in game_data.game_contestants:
        await context.presenter_page.press("body", PRESENTER_ACTION_KEY)

        await asyncio.sleep(0.5)

        if contestant.finale_answer:
            correct = contestant.finale_answer in ("4", "four")
            if correct:
                key = "1"
            else:
                key = "2"
        else:
            key = "1"

        await context.presenter_page.press("body", key)

        await asyncio.sleep(1)

    await context.presenter_page.press("body", PRESENTER_ACTION_KEY)

    await asyncio.sleep(1)

    await context.presenter_page.wait_for_url("**/endscreen", timeout=10000)

async def handle_endscreen_page(context: ContextHandler):
    # Play confetti video
    await asyncio.sleep(2)

    await context.presenter_page.press("body", PRESENTER_ACTION_KEY)

    await asyncio.sleep(15)

    await context.screenshot_views()

def to_absolute_url(page: Page, url: str):
    http_split = page.url.split("://")
    base_url = http_split[0] + "://" + http_split[1].split("/")[0]

    if url.startswith("/"):
        return f"{base_url}{url}"

    return url

async def get_all_links(page: Page) -> List[str]:
    if page.is_closed():
        return []

    links = await page.locator("a").all()
    media = (
        (await page.locator("img").all()) +
        (await page.locator("video > source").all()) +
        (await page.locator("audio > source").all())
    )

    all_tasks = []
    async with asyncio.TaskGroup() as group:
        for elem in links:
            all_tasks.append(group.create_task(elem.get_attribute("href")))

    async with asyncio.TaskGroup() as group:
        for elem in media:
            all_tasks.append(group.create_task(elem.get_attribute("src")))

    return [to_absolute_url(page, task.result()) for task in all_tasks]

async def get_broken_links(page: Page, links: List[str]) -> List[str]:
    request_tasks = []
    async with asyncio.TaskGroup() as group:
        for url in links:
            request_tasks.append((url, group.create_task(page.request.get(url))))

    broken_links = []
    for url, task in request_tasks:
        response = task.result()
        if not response.ok:
            broken_links.append(url)

    return broken_links

async def validate_links(context: ContextHandler):
    broken_links = []
    for page in [context.presenter_page] + list(context.contestant_pages.values()):
        all_links = await get_all_links(page)
        broken_links.extend(await get_broken_links(page, all_links))

    assert broken_links == [], f"There are {len(broken_links)} broken links"

    return broken_links

async def simulate_disconnect(context: ContextHandler, game_data: Game):
    contestant = random.choice(game_data.game_contestants)

    page = context.contestant_pages[contestant.contestant_id]
    page_url = page.url

    # Close page to simulate a disconnect
    await page.close()

    # Wait a random amount of time
    wait_time = random.randint(5, 30)
    print(f"Disconnecting for {wait_time} seconds...")
    await asyncio.sleep(wait_time)

    # Open page again to simulate reconnect
    print("Reconnecting...")
    page = await context.contestant_contexts[contestant.contestant_id].new_page()
    context.contestant_pages[contestant.contestant_id] = page

    await page.goto(page_url)

def transfer_pack_data(local_session: Session):
    tables = [
        Theme,
        QuestionPack,
        QuestionRound,
        QuestionCategory,
        Question,
        BuzzerSound,
    ]

    prod_config = Config(Environment.PRODUCTION)

    with PostgresDatabase(prod_config, True) as prod_session:
        for table in tables:
            results = prod_session.execute(select(table)).scalars()

            local_session.merge_all(results)
            local_session.flush()

        local_session.commit()

def do_database_setup(config: Config, database: SQLiteDatabase):
    with database as session:
        hashed_pw = get_hashed_password(PRESENTER_PASSWORD, f"{config.STATIC_FOLDER}/secret.json")
        database.create_user(PRESENTER_USER_ID, PRESENTER_USERNAME, hashed_pw)

        session.execute(text(f"UPDATE themes SET created_by = '{PRESENTER_USER_ID}'"))
        session.execute(text(f"UPDATE question_packs SET created_by = '{PRESENTER_USER_ID}'"))
        session.commit()

@pytest.mark.skipif(os.environ.get("USE_DOCKER") == "1", reason="This test can't run in Docker")
@pytest.mark.asyncio
async def test_random_game(locales, config):
    pack_name = "Året Der Gik 2026"
    rounds = 1 if pack_name in ("Året Der Gik 2026", "LoL Jeopardy v8") else 2
    seed = 1234
    random.seed(seed)

    num_contestants = 4
    contestant_names, contestant_colors = create_contestant_data(num_contestants)

    tables_to_drop = [
        User.__table__,
        AuthToken.__table__,
        Contestant.__table__,
        GamePowerUp.__table__,
        GameQuestion.__table__,
        GameContestant.__table__,
        Game.__table__,
    ]

    database = SQLiteDatabase(config)

    with database as session:
        Base.metadata.drop_all(bind=database.engine, tables=tables_to_drop)
        Base.metadata.create_all(bind=database.engine, tables=tables_to_drop)

        do_database_setup(config, database)

        async with ContextHandler(True) as context:
            #print("Transferring data from production...")
            #transfer_pack_data(session)

            game_data = await create_game(context, session, pack_name, contestant_names, contestant_colors, rounds=rounds, join_in_parallel=False)
            locales = locales[game_data.pack.language.value]["pages"]

            await asyncio.sleep(3)

            await context.start_game()
            await context.presenter_page.press("body", PRESENTER_ACTION_KEY)

            await context.wait_for_event("on_first_turn_chosen", context.presenter_context, timeout=50)

            intro_media = await context.presenter_page.query_selector("#selection-intro-media")
            async def intro_media_done():
                return intro_media is None or await intro_media.evaluate("(e) => e.ended")

            await context.wait_for_result(intro_media_done, timeout=45)

            await asyncio.sleep(1)

            curr_round = game_data.round
            questions_in_round = len(game_data.get_questions_for_round())
            question_index = 0

            while True:
                session.refresh(game_data)

                await validate_links(context)

                # Simulate a small chance of a contestant disconnecting
                if random.random() < 0.05:
                    asyncio.create_task(simulate_disconnect(context, game_data))

                match game_data.stage:
                    case StageType.SELECTION:
                        print("=" * 30, "SELECTION", "=" * 30)
                        if question_index == questions_in_round:
                            assert game_data.round == curr_round + 1
                            questions_in_round = len(game_data.get_questions_for_round())
                            question_index = 0
                            curr_round += 1

                        await handle_selection_page(context, game_data)
                    case StageType.QUESTION:
                        print("=" * 30, "QUESTION", "=" * 30)
                        await handle_question_page(context, game_data, locales["presenter/question"])
                    case StageType.FINALE_WAGER:
                        print("=" * 30, "FINALE WAGER", "=" * 30)
                        await handle_finale_wager_page(context, game_data)
                    case StageType.FINALE_QUESTION:
                        print("=" * 30, "FINALE QUESTION", "=" * 30)
                        await handle_finale_question_page(context, game_data)
                    case StageType.FINALE_RESULT:
                        print("=" * 30, "FINALE RESULT", "=" * 30)
                        await handle_finale_result_page(context, game_data)
                    case StageType.ENDED:
                        print("=" * 30, "ENDSCREEN", "=" * 30)
                        await handle_endscreen_page(context)
                        return
