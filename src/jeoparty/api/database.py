from datetime import datetime
from typing import List
from subprocess import PIPE, Popen
from time import sleep
import socket
import json
import re

from sqlalchemy import select, delete, update, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from mhooge_flask.database import SQLAlchemyDatabase
from mhooge_flask.logging import logger

from jeoparty.api.config import Config
from jeoparty.api.enums import StageType
from jeoparty.api.orm.models import *

def format_value(key, value):
    if key == "extra":
        return json.loads(value)
    elif key in ("created_at", "changed_at", "started_at", "ended_at"):
        return datetime.fromtimestamp(value).strftime("%d/%m/%Y %H:%M")

    return value

def row_factory(cursor, row):
    fields = [column[0] for column in cursor.description]
    return {key: format_value(key, value) for key, value in zip(fields, row)}

def start_ssh_tunnel():
    with open(f"{Config.STATIC_FOLDER}/secret.json") as fp:
        secrets = json.load(fp)

    jump_host = secrets["ssh_jump_host"]
    remote_host = secrets["ssh_remote_host"]

    cmd = [
        "ssh",
        "-N",
        "-L",
        f"5432:{remote_host}:5432",
        f"mikkel@{jump_host}",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ExitOnForwardFailure=yes",
    ]
    ssh_tunnel = Popen(cmd, text=True, stdout=PIPE)
    os.set_blocking(ssh_tunnel.stdout.fileno(), False)

    for _ in range(10):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(('localhost', 5432)) == 0:
                return ssh_tunnel

        sleep(1)

    return ssh_tunnel

def get_violating_key(exc: IntegrityError):
    for line in exc.args[0].split("\n"):
        if m := re.match(r"DETAIL\:\s+Key\s\((.+)\)\=\((.+)\)", line):
            return (m.group(1), m.group(2))

    return None

class Database(SQLAlchemyDatabase):
    def __init__(self, config: Config, conn_str: str):
        self.config = config
        super().__init__(conn_str, "api/orm", f"{config.RESOURCES_FOLDER}/database", True, True)

    def get_question_packs_for_user(self, user_id: str, pack_id: str | None = None, include_public: bool = False) -> List[QuestionPack] | QuestionPack:
        with self as session:
            if include_public:
                filters = [(QuestionPack.created_by == user_id) | (QuestionPack.public == True)]
            else:
                filters = [QuestionPack.created_by == user_id]

            if pack_id is not None:
                filters.append(QuestionPack.id == pack_id)

            statement = select(QuestionPack).options(
                selectinload(QuestionPack.rounds).
                selectinload(QuestionRound.categories).
                selectinload(QuestionCategory.questions)
            ).filter(
                *filters
            ).order_by(QuestionPack.created_at)

            data = session.execute(statement).scalars().all()

            if data == []:
                return [] if pack_id is None else None

            return data if pack_id is None else data[0]

    def get_themes_for_user(self, user_id: str, theme_id: str | None = None, include_public: bool = False):
        with self as session:
            if include_public:
                filters = [(Theme.created_by == user_id) | (Theme.public == True)]
            else:
                filters = [Theme.created_by == user_id]

            if theme_id is not None:
                filters.append(Theme.id == theme_id)

            statement = select(Theme).options(
                selectinload(Theme.buzzer_sounds)
            ).filter(*filters)

            data = session.execute(statement).scalars().all()

            if data == []:
                return [] if theme_id is None else None

            return data if theme_id is None else data[0]

    def _get_game_stmt(self, game_id: str):
        return select(Game).options(
            selectinload(Game.pack).options(
                selectinload(QuestionPack.rounds).selectinload(QuestionRound.categories).selectinload(QuestionCategory.questions),
                selectinload(QuestionPack.theme).selectinload(Theme.buzzer_sounds)
            )
        ).options(
            selectinload(Game.game_questions).selectinload(GameQuestion.question)
        ).options(
            selectinload(Game.game_contestants).options(
                selectinload(GameContestant.contestant), selectinload(GameContestant.power_ups)
            )
        ).filter(Game.id == game_id)

    def get_game_from_id(self, game_id: str, session: Session | None = None):
        statement = self._get_game_stmt(game_id)
    
        if session:
            return session.execute(statement).scalar_one_or_none()

        with self as session:
            return session.execute(statement).scalar_one_or_none()

    def get_game_from_code(self, join_code: str):
        with self as session:
            statement = select(Game).options(
                selectinload(Game.pack).options(
                    selectinload(QuestionPack.rounds).selectinload(QuestionRound.categories).selectinload(QuestionCategory.questions),
                    selectinload(QuestionPack.theme).selectinload(Theme.buzzer_sounds)
                )
            ).options(
                selectinload(Game.game_questions).selectinload(GameQuestion.question)
            ).options(
                selectinload(Game.game_contestants).selectinload(GameContestant.power_ups)
            ).filter(Game.join_code == join_code)

            return session.execute(statement).scalar_one_or_none()

    def get_unique_join_code(self, join_code: str):
        with self as session:
            statement = select(func.count()).select_from(Game).where(Game.join_code == join_code, Game.ended_at == None)
            count = session.execute(statement).scalar()
            if not count:
                return join_code

            return f"{join_code}_{count}"

    def get_games_for_user(self, user_id: str, game_id: str | None = None):
        with self as session:
            statement = select(Game).options(
                selectinload(Game.pack).selectinload(QuestionPack.rounds).selectinload(QuestionRound.categories).selectinload(QuestionCategory.questions)
            ).options(
                selectinload(Game.game_questions).selectinload(GameQuestion.question)
            ).options(
                selectinload(Game.game_contestants).selectinload(GameContestant.power_ups)
            ).filter(Game.created_by == user_id)

            if game_id is not None:
                statement = statement.filter(Game.id == game_id)

            statement = statement.order_by(Game.started_at)

            data = session.execute(statement).scalars().all()
            if data == []:
                return [] if game_id is None else None

            return data if game_id is None else data[0]

    def get_contestants_for_game(self, game_id: str) -> List[GameContestant]:
        with self as session:
            statement = select(GameContestant).options(
                selectinload(GameContestant.power_ups)
            ).filter(GameContestant.game_id == game_id)

            return session.execute(statement).scalars().all()

    def get_contestant_from_id(self, user_id: str) -> Contestant | None:
        with self as session:
            statement = select(Contestant).options(
                selectinload(Contestant.game_contestants)
            ).filter(Contestant.id == user_id)

            return session.execute(statement).scalar_one_or_none()

    def get_all_contestants(self) -> List[Contestant]:
        with self as session:
            statement = select(Contestant).options(selectinload(Contestant.game_contestants))

            return session.execute(statement).scalars().all()

    def create_question_pack(self, pack_model: QuestionPack):
        with self as session:
            session.add(pack_model)
            session.flush()

            rounds_to_create = []
            if pack_model.rounds == []:
                rounds_to_create = [(1, self.config.DEFAULT_ROUND_NAMES[0])]
                if pack_model.include_finale:
                    rounds_to_create.append((2, self.config.DEFAULT_FINALE_NAME))

            for (round_num, name) in rounds_to_create:
                session.add(QuestionRound(pack_id=pack_model.id, name=name, round=round_num))

            session.commit()

            session.refresh(pack_model)

            return pack_model

    def create_game(self, game_model: Game):
        with self as session:
            session.add(game_model)
            session.flush()

            # Add a fresh batch of game questions
            game_questions = [
                GameQuestion(
                    game_id=game_model.id,
                    question_id=question.id,
                ) 
                for question in self.get_question_packs_for_user(game_model.created_by, game_model.pack_id, True).get_all_questions()
            ]
            session.add_all(game_questions)

            session.commit()
            session.refresh(game_model)

            return game_model

    def delete_game(self, game_id: str):
        with self as session:
            game_stmt = delete(Game).where(Game.id == game_id)
            game_contestant_stmt = delete(GameContestant).where(GameContestant.game_id == game_id)
            game_questions_stmt = delete(GameQuestion).where(GameQuestion.game_id == game_id)

            session.execute(game_stmt)
            session.execute(game_contestant_stmt)
            session.execute(game_questions_stmt)

            session.commit()

    def _get_update_statement(self, old_model: Base, new_model: Base, id_key: str = "id"):
        changed_columns = {}
        for c in old_model.__table__.columns:
            key = c.name
            if key == id_key:
                continue

            old_value = getattr(old_model, key)
            new_value = getattr(new_model, key)

            if old_value != new_value:
                changed_columns[key] = new_value

        if changed_columns == {}:
            return None

        _class = type(old_model)
        return update(_class).where(getattr(_class, id_key) == getattr(old_model, id_key)).values(**changed_columns)

    def save_or_update(self, model: Base, old_model: Base | None = None, id_key: str = "id"):
        with self as session:
            model_to_return = None
            if old_model is not None:
                update_stmt = self._get_update_statement(old_model, model, id_key)
                if update_stmt is not None:
                    session.execute(update_stmt)
                    model_to_return = old_model
            else:
                session.add(model)
                model_to_return = model

            if model_to_return is not None:
                session.commit()
                if old_model is not None:
                    session.refresh(model_to_return)
            else:
                model_to_return = old_model

            return model_to_return

    def save_models(self, *models: Base | List[Base]):
        with self as session:
            session.add_all(models)
            session.commit()

            for model in models:
                session.refresh(model)

    def delete_models(self, *models: Base | List[Base]):
        with self as session:
            for model in models:
                stmt = delete(model.__class__).where(getattr(model.__class__, "id") == getattr(model, "id"))
                session.execute(stmt)

            session.commit()

    def save_game(self, game_model: Game):
        if game_model.stage is StageType.ENDED:
            game_model.ended_at = datetime.now()

        with self as session:
            session.add(game_model)

            session.commit()
            session.refresh(game_model)

    def save_contenstant(self, contestant_model: Contestant):
        with self as session:
            session.add(contestant_model)

            session.commit()
            session.refresh(contestant_model)

    def add_contestant_to_game(self, game_contestant_model: GameContestant, use_powerups: bool):
        with self as session:
            session.add(game_contestant_model)

            session.flush()
            session.refresh(game_contestant_model)

            if use_powerups:
                # Add power-ups to contestant
                power_ups = [
                    GamePowerUp(
                        contestant_id=game_contestant_model.id,
                        type=power_up
                    )
                    for power_up in PowerUpType
                ]

                session.add_all(power_ups)

            session.commit()

            session.refresh(game_contestant_model)

    def get_model_from_id(self, model: type[Base], data: Dict[str, Any], key_name: str = "id"):
        with self as session:
            key_value = data.get(key_name)
            if key_value is None:
                return None

            stmt = select(model).where(getattr(model, key_name) == key_value)
            try:
                return session.execute(stmt).scalar_one()
            except Exception:
                return None

    def create_or_get_model(self, session: Session, model: type[Base], data: Dict[str, Any], key_name: str = "id"):
        key_value = data.get(key_name)
        if key_value is None:
            return None

        stmt = select(model).where(getattr(model, key_name) == key_value)
        result = session.execute(stmt).first()

        if result is not None:
            return result

        model_instance = model(**data)
        session.add(model_instance)

        return model_instance

    def update_question_pack(self, data: Dict[str, Any]):
        data_to_delete = []
        new_ids = []

        with self as session:
            pack_model = session.execute(select(QuestionPack).where(QuestionPack.id == data["id"])).scalar_one()
            pack_data = {
                k: v for k, v in data.items() if not isinstance(v, list) and k != "id"
            }
            pack_data["created_at"] = pack_model.created_at

            update_stmt = update(QuestionPack).where(QuestionPack.id == pack_model.id).values(**pack_data)

            session.execute(update_stmt)

            # Unpack rounds, categories, and questions into separate models
            for round_index, round_data in enumerate(data["rounds"]):
                round_data["pack_id"] = pack_model.id

                if round_data.get("deleted", False):
                    if (round_id := round_data.get("id")):
                        data_to_delete.append((QuestionRound, round_id))
                    continue

                category_models = []
                for category_data in round_data["categories"]:
                    if category_data.get("deleted", False):
                        if (category_id := category_data.get("id")):
                            data_to_delete.append((QuestionCategory, category_id))
                    else:
                        category_models.append(category_data)

                del round_data["categories"]
                new_round_model = QuestionRound(**round_data)

                if "id" in round_data:
                    round_model = self.get_model_from_id(QuestionRound, round_data)
                    update_stmt = self._get_update_statement(round_model, new_round_model)

                    if update_stmt is not None:
                        session.execute(update_stmt)
                else:
                    round_model = new_round_model
                    session.add(round_model)
                    session.flush()

                    new_ids.append({"round": round_index, "id": round_model.id})

                category_index = 0
                for category_index, category_data in enumerate(category_models):
                    category_data["round_id"] = round_model.id

                    question_models = []
                    for question_data in category_data["questions"]:
                        if question_data.get("deleted", False):
                            if (question_id := question_data.get("id")):
                                data_to_delete.append((Question, question_id))
                        else:
                            question_models.append(question_data)

                    category_data["order"] = category_index
                    del category_data["questions"]
                    new_category_model = QuestionCategory(**category_data)

                    if "id" in category_data:
                        category_model = self.get_model_from_id(QuestionCategory, category_data)
                        update_stmt = self._get_update_statement(category_model, new_category_model)

                        if update_stmt is not None:
                            session.execute(update_stmt)
                    else:
                        category_model = new_category_model
                        session.add(category_model)
                        session.flush()

                        new_ids.append(
                            {
                                "round": round_index,
                                "category": category_index,
                                "id": category_model.id,
                                "round_id": round_model.id
                            }
                        )

                    for question_index, question_data in enumerate(question_models):
                        question_data["category_id"] = category_model.id
                        if question_data["extra"] == {}:
                            question_data["extra"] = None

                        new_question_model = Question(**question_data)

                        if "id" in question_data:
                            question_model = self.get_model_from_id(Question, question_data)
                            update_stmt = self._get_update_statement(question_model, new_question_model)
                            if update_stmt is not None:
                                session.execute(update_stmt)
                        else:
                            question_model = new_question_model
                            session.add(question_model)
                            session.flush()

                            new_ids.append(
                                {
                                    "round": round_index,
                                    "category": category_index,
                                    "question": question_index,
                                    "id": question_model.id,
                                    "round_id": round_model.id,
                                    "category_id": category_model.id
                                }
                            )

                    category_index += 1

            # Perform deletes if there are any
            for model, model_id in data_to_delete:
                session.execute(delete(model).where(model.id == model_id))

            session.commit()

            return new_ids

    def delete_question_pack(self, pack_id: str):
        with self as session:
            stmt = delete(QuestionPack).where(QuestionPack.id == pack_id)
            session.execute(stmt)

            session.commit()

    def clear_tables(self, *tables_filter: List[Base]):
        with self as session:
            if tables_filter == []:
                tables = [Base.metadata.tables[table_name] for table_name in Base.metadata.tables]
            else:
                tables = tables_filter

            for table in tables:
                session.execute(delete(table))

            session.commit()

class PostgresDatabase(Database):
    def __init__(self, config: Config, ssh_tunnel: bool = False):
        self.ssh_tunnel = None
        if ssh_tunnel:
            self.ssh_tunnel = start_ssh_tunnel()

        super().__init__(config, config.psql_conn_str)

        db_name = self.engine.url.database
        db_host = self.engine.url.host
        db_port = self.engine.url.port
        logger.info(f"Connected to database '{db_name}' at '{db_host}:{db_port}'")

    @property
    def engine_properties(self):
        return {"pool_recycle": 300, "pool_size": 5}

class SQLiteDatabase(Database):
    def __init__(self, config: Config):
        super().__init__(config, config.sqlite_conn_str)
