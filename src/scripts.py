from argparse import ArgumentParser
import asyncio
import os
from inspect import iscoroutinefunction
from glob import glob
from uuid import uuid4

from flask import json
import requests
from sqlalchemy import text
from mhooge_flask.database import Base

from jeoparty.api.config import Config, get_buzz_sound_path
from jeoparty.api.database import Database, PostgresDatabase, start_ssh_tunnel
from jeoparty.api.enums import Environment, StageType
from jeoparty.api.orm.models import BuzzerSound

class ScriptRunner:
    def fetch_resource(self):
        valid_image_filetypes = [
            "image/apng",
            "image/gif",
            "image/jpeg",
            "image/jpg",
            "image/pjpeg",
            "image/png",
            "image/webp",
        ]

        valid_video_filetypes = [
            "video/webm",
            "video/mp4",
        ]

        url = "https://imengine.public.mhm.infomaker.io/?uuid=422c3ae2-436b-531a-b1b1-07721245ec2f"

        # First try to do an 'options' request to just get content-type header
        response = requests.options(url)
        content_type = None

        all_valid_types = valid_image_filetypes + valid_video_filetypes

        if response.status_code == 200:
            content_type = response.headers.get("Content-Type")

        if content_type is None or content_type not in all_valid_types:
            # If response is invalid, return error
            response = requests.get(url)
            if response.status_code != 200:
                print("It didn't work 2...", "Status:", response.status_code, response.text)
                return

            # If content-type was valid or 'options' request failed, get the full file
            content_type = response.headers.get("Content-Type")
            if content_type not in all_valid_types:
                print("It didn't work 3...", "Content-Type", content_type)
                return

            print("It worked!", content_type)

    def intfar_winner_call(self):
        player_data = [
            dict(
                game_id="id",
                name="Dave",
                color="#f30b0b",
                contestant_id="115142485579137029",
                score=800,
                buzzes=4,
                hits=2,
                misses=2,
            ),
            dict(
                game_id="id",
                name="Murt",
                color="#f30b0b",
                contestant_id="172757468814770176",
                score=500,
                buzzes=4,
                hits=3,
                misses=1,
            ),
            dict(
                game_id="id",
                contestant_id="331082926475182081",
                name="Muds",
                color="#f30b0b",
                score=-1200,
                buzzes=6,
                hits=1,
                misses=5,
            ),
            dict(
                game_id="id",
                name="Nø",
                color="#f30b0b",
                contestant_id="347489125877809155",
                score=-200,
                buzzes=1,
                hits=0,
                misses=1,
            )
        ]

        with open(f"{Config.STATIC_FOLDER}/secret.json", "r", encoding="utf-8") as fp:
            data = json.load(fp)
            admin_id = data["intfar_disc_id"]
            token = data["intfar_user_id"]

        request_json = {"player_data": player_data, "disc_id": admin_id, "token": token}
        response = requests.post(f"http://localhost:5000/intfar/lan/jeopardy_winner", json=request_json)

        print(response.text, response.status_code)

    def delete_game(self, game_id: str):
        database = Database(Config())
        database.delete_game(game_id)

    def insert_buzzer_sounds(self, theme_id: str):
        folder = get_buzz_sound_path(theme_id)
        sound_files = glob(f"{folder}/*.mp3")
        database = Database(Config())

        with database as session:
            models = []
            for path in sound_files:
                filename = os.path.basename(path)

                correct = 1
                while True:
                    try:
                        correct = int(input(f"{filename}: "))
                        if correct in (0, 1):
                            break
                    except ValueError:
                        continue

                models.append(
                    BuzzerSound(
                        theme_id=theme_id,
                        filename=filename,
                        correct=correct,
                    )
                )

            session.add_all(models)
            session.commit()

    def copy_game_state(self, game_id: str):
        database = Database(Config())

        with database as session:
            game = database.get_game_from_id(game_id)

            new_game_id = str(uuid4())

            game_questions = []
            for question in game.game_questions:
                session.expunge(question)

                question.game_id = new_game_id

                game_questions.append(question)

            session.add_all(game_questions)
            session.commit()

            session.expunge(game)

            game.id = new_game_id
            game.title = "Julequiz"
            game.join_code = "julequiz"
            game.stage = StageType.LOBBY

            session.add(game)
            session.commit()

    def test_db_conn(self):
        with Database(Config()) as session:
            result = session.execute(text("SELECT 1"))
            print(result)

    def dev_etl(self):
        from sqlalchemy import select, insert

        prod_config = Config(Environment.PRODUCTION)
        dev_config = Config(Environment.DEVELOPMENT)

        try:
            tunnel = start_ssh_tunnel()

            prod_database = PostgresDatabase(prod_config)
            dev_database = PostgresDatabase(dev_config)
            with prod_database as prod_session:
                with dev_database as dev_session:
                    Base.metadata.drop_all(dev_database.engine)
                    Base.metadata.create_all(dev_database.engine)

                    tables = list(Base.metadata.tables.keys())

                    # Re-order some tables
                    tables.remove("game_contestants")
                    tables.append("game_contestants")
                    tables.remove("game_questions")
                    tables.append("game_questions")
                    tables.remove("game_power_ups")
                    tables.append("game_power_ups")

                    for table_name in tables:
                        table = Base.metadata.tables[table_name]
                        print(f"Transfering data from '{table_name}'")

                        results = prod_session.execute(select(table))
                        for row in results:
                            dev_session.execute(insert(table).values(row))

                        dev_session.commit()
        finally:
            tunnel.kill()
            tunnel.wait()

    def transfer_to_postgres(self):
        print("Don't run this!")
        return
        from sqlalchemy import create_engine, select, insert
        from sqlalchemy.orm import sessionmaker

        try:
            tunnel = start_ssh_tunnel()

            database = Database(Config(Environment.PRODUCTION))
            with database as session_postgres:
                engine_sqlite = create_engine(f"sqlite:///{Config.RESOURCES_FOLDER}/database/database.db")
                with sessionmaker(bind=engine_sqlite)() as session_sqlite:
                    Base.metadata.drop_all(database.engine)
                    Base.metadata.create_all(database.engine)

                    tables = list(Base.metadata.tables.keys())

                    # Move some tables to the back of the list since they depend on other tables
                    tables_to_reorder = ["game_contestants", "game_power_ups", "game_questions"]

                    for table in tables_to_reorder:
                        tables.remove(table)
                        tables.append(table)

                    for table_name in tables:
                        table = Base.metadata.tables[table_name]
                        print(f"Transfering data from '{table_name}'")

                        results = session_sqlite.execute(select(table))
                        for row in results:
                            session_postgres.execute(insert(table).values(row))

                        session_postgres.commit()

                engine_sqlite.dispose()
        finally:
            tunnel.kill()
            tunnel.wait()

if __name__ == "__main__":
    PARSER = ArgumentParser()

    TEST_RUNNER = ScriptRunner()
    FUNCS = [
        func
        for func in TEST_RUNNER.__dir__()
        if not func.startswith("_") and callable(getattr(TEST_RUNNER, func))
    ]

    PARSER.add_argument("func", choices=FUNCS)
    PARSER.add_argument("args", nargs="*")

    ARGS = PARSER.parse_args()

    func = getattr(TEST_RUNNER, ARGS.func)

    if iscoroutinefunction(func):
        asyncio.run(func(*ARGS.args))
    else:
        func(*ARGS.args)
