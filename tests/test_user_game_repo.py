"""Tests for UserGameRepository and UserGameAnalysisRepository."""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from fastapi import HTTPException
from pydantic import ValidationError

from katrain.web.core import models_db
from katrain.web.core.user_game_repo import UserGameRepository, UserGameAnalysisRepository
from katrain.web.api.v1.endpoints.user_games import UserGameCreate, create_user_game, get_user_game, list_user_games


@pytest.fixture
def db_session():
    """Create an in-memory SQLite database for testing."""
    engine = create_engine("sqlite:///:memory:")
    models_db.Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)

    # Create a test user
    session = SessionLocal()
    user = models_db.User(username="testuser", hashed_password="fakehash")
    session.add(user)
    session.commit()
    session.refresh(user)
    user_id = user.id
    session.close()

    return SessionLocal, user_id


def add_active_game(factory, user_id: int, game_id: str = "reserved-active"):
    with factory() as db:
        db.add(
            models_db.AiLadderActiveGame(
                game_id=game_id,
                user_id=user_id,
                origin_device_id="board-origin",
                origin_session_id="session-origin",
                state="active",
                version=1,
                reservation_key_hash="a" * 64,
                user_color="B",
                game_type="ai_ladder_ranked",
                opponent_rung=16,
                opponent_rank_name="5级",
                opponent_config_snapshot={"config_digest": "d", "config_version": "v"},
                opponent_certification_status="certified",
                opponent_availability="available",
                opponent_route="server",
                ai_subtype="ai:ladder",
                execution_identity="identity",
                rules_snapshot={"board_size": 19, "rules": "chinese", "komi": 7.5},
                time_control_snapshot={"time_enabled": False},
            )
        )
        db.commit()


class TestUserGameRepository:
    @pytest.mark.parametrize("platform", ["golaxy", "ogs", "fox", None])
    def test_post_get_and_list_keep_platform_without_changing_game_classification(self, db_session, platform):
        factory, user_id = db_session
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(user_game_repo=UserGameRepository(factory)))
        )
        user = SimpleNamespace(id=user_id)
        sgf = "(;FF[4]KTP[golaxy];B[aa])"
        created = asyncio.run(
            create_user_game(
                request, UserGameCreate(sgf_content=sgf, source="play_ai", game_type="free", platform=platform), user
            )
        )
        fetched = asyncio.run(get_user_game(request, created["id"], user))
        listed = asyncio.run(list_user_games(request, current_user=user))["items"][0]

        for game in (created, fetched, listed):
            assert game["platform"] == platform
            assert game["source"] == "play_ai"
            assert game["game_type"] == "free"
        assert fetched["sgf_content"] == sgf

    def test_post_rejects_unknown_platform(self):
        with pytest.raises(ValidationError):
            UserGameCreate(sgf_content="(;FF[4])", source="play_ai", platform="guessed")

    def test_imported_platform_sgf_does_not_claim_played_origin(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)
        sgf = "(;FF[4]KTP[golaxy]PB[Me]RE[B+R];B[aa])"

        game = repo.create(user_id=user_id, sgf_content=sgf, source="import")

        assert game["platform"] is None
        assert game["source"] == "import"
        assert game["game_type"] is None
        assert game["user_color"] is None
        assert game["sgf_content"] == sgf

    def test_generic_create_cannot_claim_an_active_ranked_game_id(self, db_session):
        factory, user_id = db_session
        add_active_game(factory, user_id)
        repo = UserGameRepository(factory)

        assert repo.is_ai_ladder_game_id_reserved("reserved-active")
        with pytest.raises(ValueError, match="reserved"):
            repo.create(
                user_id=user_id,
                game_id="reserved-active",
                sgf_content="(;FF[4])",
                source="research",
            )

    def test_public_create_api_rejects_an_active_ranked_game_id(self, db_session):
        factory, user_id = db_session
        add_active_game(factory, user_id)
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(user_game_repo=UserGameRepository(factory)))
        )

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                create_user_game(
                    request,
                    UserGameCreate(id="reserved-active", sgf_content="(;FF[4])", source="research"),
                    SimpleNamespace(id=user_id),
                )
            )
        assert exc_info.value.status_code == 409

    def test_create_game(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)

        game = repo.create(
            user_id=user_id,
            sgf_content="(;FF[4]SZ[19];B[pd];W[dp])",
            source="research",
            title="Test Game",
            player_black="Alice",
            player_white="Bob",
            board_size=19,
            move_count=2,
        )

        assert game["id"] is not None
        assert game["title"] == "Test Game"
        assert game["player_black"] == "Alice"
        assert game["sgf_content"] == "(;FF[4]SZ[19];B[pd];W[dp])"

    def test_create_and_read_nullable_origin_device_id(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)

        from_device = repo.create(
            user_id=user_id,
            sgf_content="(;FF[4]C[from-board])",
            source="play_human",
            origin_device_id="board-001",
        )
        legacy = repo.create(user_id=user_id, sgf_content="(;FF[4]C[legacy])", source="import")

        assert from_device["origin_device_id"] == "board-001"
        assert repo.get(from_device["id"], user_id)["origin_device_id"] == "board-001"
        assert legacy["origin_device_id"] is None
        assert {game["origin_device_id"] for game in repo.list(user_id)["items"]} == {"board-001", None}

    def test_ranked_authoritative_create_keeps_origin_device_immutable(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)
        kwargs = {
            "sgf_content": "(;FF[4]RE[B+R])",
            "result": "B+R",
            "origin_device_id": "board-ranked",
        }

        created = repo.create_ai_ladder_ranked(user_id=user_id, game_id="ranked-origin", **kwargs)
        assert created["origin_device_id"] == "board-ranked"

        with pytest.raises(ValueError, match="immutable"):
            repo.create_ai_ladder_ranked(
                user_id=user_id,
                game_id="ranked-origin",
                **{**kwargs, "origin_device_id": "forged-device"},
            )

    def test_user_game_create_contract_accepts_origin_but_still_identifies_ranked_rows(self):
        payload = UserGameCreate(
            sgf_content="(;FF[4])",
            source="play_ai",
            game_type="ai_ladder_ranked",
            origin_device_id="board-002",
        )

        assert payload.origin_device_id == "board-002"
        assert payload.game_type == "ai_ladder_ranked"

    def test_get_game(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)

        created = repo.create(user_id=user_id, sgf_content="(;FF[4])", source="research")
        fetched = repo.get(created["id"], user_id)

        assert fetched is not None
        assert fetched["id"] == created["id"]
        assert fetched["sgf_content"] == "(;FF[4])"

    def test_get_nonexistent_game(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)

        result = repo.get("nonexistent", user_id)
        assert result is None

    def test_list_games(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)

        repo.create(user_id=user_id, sgf_content="(;FF[4]C[1])", source="research", title="Game 1")
        repo.create(user_id=user_id, sgf_content="(;FF[4]C[2])", source="research", title="Game 2")
        repo.create(user_id=user_id, sgf_content="(;FF[4]C[3])", source="research", title="Game 3")

        result = repo.list(user_id=user_id)
        assert result["total"] == 3
        assert len(result["items"]) == 3

    def test_list_with_pagination(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)

        for i in range(5):
            repo.create(user_id=user_id, sgf_content=f"(;FF[4]C[{i}])", source="research")

        page1 = repo.list(user_id=user_id, page=1, page_size=2)
        assert page1["total"] == 5
        assert len(page1["items"]) == 2
        assert page1["page"] == 1

        page2 = repo.list(user_id=user_id, page=2, page_size=2)
        assert len(page2["items"]) == 2

    def test_list_with_category_filter(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)

        repo.create(user_id=user_id, sgf_content="(;FF[4]C[game])", source="research", category="game")
        repo.create(user_id=user_id, sgf_content="(;FF[4]C[position])", source="research", category="position")

        games = repo.list(user_id=user_id, category="game")
        assert games["total"] == 1
        positions = repo.list(user_id=user_id, category="position")
        assert positions["total"] == 1

    def test_list_with_search(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)

        repo.create(user_id=user_id, sgf_content="(;FF[4])", source="research", player_black="Ke Jie")
        repo.create(user_id=user_id, sgf_content="(;FF[4])", source="research", player_black="Lee Sedol")

        result = repo.list(user_id=user_id, q="Ke")
        assert result["total"] == 1
        assert result["items"][0]["player_black"] == "Ke Jie"

    def test_update_game(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)

        created = repo.create(user_id=user_id, sgf_content="(;FF[4])", source="research", title="Old Title")
        updated = repo.update(created["id"], user_id, title="New Title")

        assert updated is not None
        assert updated["title"] == "New Title"

    def test_delete_game(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)

        created = repo.create(user_id=user_id, sgf_content="(;FF[4])", source="research")
        assert repo.delete(created["id"], user_id) is True
        assert repo.get(created["id"], user_id) is None

    def test_delete_nonexistent(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)

        assert repo.delete("nonexistent", user_id) is False

    def test_sgf_hash_generated(self, db_session):
        factory, user_id = db_session
        repo = UserGameRepository(factory)

        game = repo.create(user_id=user_id, sgf_content="(;FF[4])", source="research")
        # sgf_hash is not in the returned dict by default, but the DB has it
        # We verify it was created without errors (the hash computation ran)
        assert game["id"] is not None


class TestUserGameAnalysisRepository:
    def test_upsert_and_get(self, db_session):
        factory, user_id = db_session
        game_repo = UserGameRepository(factory)
        analysis_repo = UserGameAnalysisRepository(factory)

        game = game_repo.create(user_id=user_id, sgf_content="(;FF[4])", source="research")
        game_id = game["id"]

        # Insert
        result = analysis_repo.upsert(
            game_id=game_id,
            move_number=0,
            status="complete",
            winrate=0.52,
            score_lead=1.5,
            visits=500,
        )
        assert result["move_number"] == 0
        assert result["winrate"] == pytest.approx(0.52)
        assert result["score_lead"] == pytest.approx(1.5)

    def test_upsert_update_existing(self, db_session):
        factory, user_id = db_session
        game_repo = UserGameRepository(factory)
        analysis_repo = UserGameAnalysisRepository(factory)

        game = game_repo.create(user_id=user_id, sgf_content="(;FF[4])", source="research")
        game_id = game["id"]

        # Insert then update
        analysis_repo.upsert(game_id=game_id, move_number=1, winrate=0.50, visits=100)
        updated = analysis_repo.upsert(game_id=game_id, move_number=1, winrate=0.55, visits=500)

        assert updated["winrate"] == pytest.approx(0.55)
        assert updated["visits"] == 500

    def test_get_analysis_range(self, db_session):
        factory, user_id = db_session
        game_repo = UserGameRepository(factory)
        analysis_repo = UserGameAnalysisRepository(factory)

        game = game_repo.create(user_id=user_id, sgf_content="(;FF[4])", source="research")
        game_id = game["id"]

        for i in range(5):
            analysis_repo.upsert(game_id=game_id, move_number=i, winrate=0.5 + i * 0.01)

        # Get all
        all_analysis = analysis_repo.get_analysis(game_id)
        assert len(all_analysis) == 5

        # Get range
        subset = analysis_repo.get_analysis(game_id, start_move=2, limit=2)
        assert len(subset) == 2
        assert subset[0]["move_number"] == 2
        assert subset[1]["move_number"] == 3

    def test_get_move_analysis(self, db_session):
        factory, user_id = db_session
        game_repo = UserGameRepository(factory)
        analysis_repo = UserGameAnalysisRepository(factory)

        game = game_repo.create(user_id=user_id, sgf_content="(;FF[4])", source="research")
        game_id = game["id"]

        analysis_repo.upsert(game_id=game_id, move_number=5, winrate=0.48, move="D4", actual_player="B")

        result = analysis_repo.get_move_analysis(game_id, 5)
        assert result is not None
        assert result["move"] == "D4"
        assert result["actual_player"] == "B"

    def test_get_nonexistent_move_analysis(self, db_session):
        factory, user_id = db_session
        game_repo = UserGameRepository(factory)
        analysis_repo = UserGameAnalysisRepository(factory)

        game = game_repo.create(user_id=user_id, sgf_content="(;FF[4])", source="research")
        result = analysis_repo.get_move_analysis(game["id"], 999)
        assert result is None

    def test_analysis_with_json_fields(self, db_session):
        factory, user_id = db_session
        game_repo = UserGameRepository(factory)
        analysis_repo = UserGameAnalysisRepository(factory)

        game = game_repo.create(user_id=user_id, sgf_content="(;FF[4])", source="research")
        game_id = game["id"]

        import json

        top_moves = json.dumps([{"move": "D4", "winrate": 0.52, "visits": 300}])
        analysis_repo.upsert(
            game_id=game_id,
            move_number=1,
            top_moves=top_moves,
            is_brilliant=True,
            is_mistake=False,
        )

        result = analysis_repo.get_move_analysis(game_id, 1)
        assert result["top_moves"] is not None
        assert result["is_brilliant"] is True
        assert result["is_mistake"] is False


def test_historical_display_uses_owner_and_saved_seat_without_changing_stored_names(db_session):
    factory, user_id = db_session
    internal = "u_0123456789abcdefabcd"
    with factory() as db:
        user = db.get(models_db.User, user_id)
        user.username = internal
        user.public_username = "公开棋手"
        db.commit()
    repo = UserGameRepository(factory)
    saved = repo.create(
        user_id, "(;SZ[19]PB[old];B[aa])", "play_ai", player_black=internal, player_white="KataGo", user_color="B"
    )
    for row in (repo.get(saved["id"], user_id), repo.list(user_id)["items"][0]):
        assert row["display_player_black"] == "公开棋手"
        assert row["player_black"] == internal
        assert row["display_player_white"] == "KataGo"
    with factory() as db:
        assert db.get(models_db.UserGame, saved["id"]).player_black == internal
    # No saved seat means no nickname-based account guess.
    unknown = repo.create(user_id, "(;SZ[19];B[bb])", "play_human", player_black=internal, player_white="公开棋手")
    assert unknown["display_player_black"] == ""
    assert unknown["display_player_white"] == "公开棋手"
    for source, platform in [("import", None), ("research", None), ("play_local", None)]:
        external = repo.create(
            user_id,
            f"(;SZ[19]GC[{source}-{platform}];B[cc])",
            source,
            player_black=internal,
            user_color="B",
            platform=platform,
        )
        assert external.get("display_player_black", external["player_black"]) == internal
    ogs = repo.create(
        user_id,
        "(;SZ[19]GC[play_human-ogs];B[dd])",
        "play_human",
        player_black=internal,
        player_white="OGS Opponent",
        user_color="B",
        platform="ogs",
        game_type="pvp_online",
    )
    ogs_listed = next(item for item in repo.list(user_id)["items"] if item["id"] == ogs["id"])
    for row in (ogs, repo.get(ogs["id"], user_id), ogs_listed):
        assert row["display_player_black"] == "公开棋手"
        assert row["player_black"] == internal
        assert row["display_player_white"] == "OGS Opponent"


def test_platform_games_project_owner_public_name_and_preserve_external_seats(db_session):
    factory, user_id = db_session
    internal = "u_0123456789abcdefabcd"
    external_handle = "u_bbbbbbbbbbbbbbbbbbbb"
    with factory() as db:
        user = db.get(models_db.User, user_id)
        user.username = internal
        user.public_username = "公开棋手"
        db.commit()
    repo = UserGameRepository(factory)

    # Golaxy AI games: owner can sit on White or Black; external engine name stays verbatim.
    golaxy_white = repo.create(
        user_id,
        "(;SZ[19]GC[golaxy-w];B[aa])",
        "play_ai",
        player_black="[golaxy] 星皮猴",
        player_white=internal,
        user_color="W",
        platform="golaxy",
    )
    golaxy_black = repo.create(
        user_id,
        "(;SZ[19]GC[golaxy-b];B[ab])",
        "play_ai",
        player_black=internal,
        player_white="[golaxy] 星皮猴",
        user_color="B",
        platform="golaxy",
    )
    listed_by_id = {item["id"]: item for item in repo.list(user_id)["items"]}
    for row in (golaxy_white, repo.get(golaxy_white["id"], user_id), listed_by_id[golaxy_white["id"]]):
        assert row["display_player_white"] == "公开棋手"
        assert row["player_white"] == internal
        assert row["display_player_black"] == "[golaxy] 星皮猴"
    for row in (golaxy_black, repo.get(golaxy_black["id"], user_id), listed_by_id[golaxy_black["id"]]):
        assert row["display_player_black"] == "公开棋手"
        assert row["player_black"] == internal
        assert row["display_player_white"] == "[golaxy] 星皮猴"

    # OGS online PvP: owner projects public name; arbitrary external opponent handle stays untouched.
    ogs_pvp = repo.create(
        user_id,
        "(;SZ[19]GC[ogs-pvp];B[ac])",
        "play_human",
        player_black=internal,
        player_white=external_handle,
        user_color="B",
        platform="ogs",
        game_type="pvp_online",
    )
    listed_by_id = {item["id"]: item for item in repo.list(user_id)["items"]}
    for row in (ogs_pvp, repo.get(ogs_pvp["id"], user_id), listed_by_id[ogs_pvp["id"]]):
        assert row["display_player_black"] == "公开棋手"
        assert row["player_black"] == internal
        assert row["display_player_white"] == external_handle
        assert row["player_white"] == external_handle

    # Platform row whose user_color seat holds a different external nick must not overwrite it with owner.public_username.
    unrelated_seat = repo.create(
        user_id,
        "(;SZ[19]GC[golaxy-unrelated];B[ad])",
        "play_ai",
        player_black="golaxy_bound_nick",
        player_white="[golaxy] 星皮猴",
        user_color="B",
        platform="golaxy",
    )
    listed_by_id = {item["id"]: item for item in repo.list(user_id)["items"]}
    for row in (unrelated_seat, repo.get(unrelated_seat["id"], user_id), listed_by_id[unrelated_seat["id"]]):
        assert row["display_player_black"] == "golaxy_bound_nick"
        assert row["player_black"] == "golaxy_bound_nick"
        assert row["display_player_white"] == "[golaxy] 星皮猴"


def test_platform_owner_without_public_username_never_leaks_internal_handle(db_session):
    factory, user_id = db_session
    internal = "u_0123456789abcdefabcd"
    external_handle = "u_bbbbbbbbbbbbbbbbbbbb"
    with factory() as db:
        user = db.get(models_db.User, user_id)
        user.username = internal
        user.public_username = None
        db.commit()
    repo = UserGameRepository(factory)

    golaxy = repo.create(
        user_id,
        "(;SZ[19]GC[golaxy-unclaimed];B[ae])",
        "play_ai",
        player_black="[golaxy] 星皮猴",
        player_white=internal,
        user_color="W",
        platform="golaxy",
    )
    ogs = repo.create(
        user_id,
        "(;SZ[19]GC[ogs-unclaimed];B[af])",
        "play_human",
        player_black=internal,
        player_white=external_handle,
        user_color="B",
        platform="ogs",
        game_type="pvp_online",
    )
    listed_by_id = {item["id"]: item for item in repo.list(user_id)["items"]}
    for row in (golaxy, repo.get(golaxy["id"], user_id), listed_by_id[golaxy["id"]]):
        assert row["display_player_white"] == ""
        assert row["player_white"] == internal
        assert row["display_player_black"] == "[golaxy] 星皮猴"
    for row in (ogs, repo.get(ogs["id"], user_id), listed_by_id[ogs["id"]]):
        assert row["display_player_black"] == ""
        assert row["player_black"] == internal
        assert row["display_player_white"] == external_handle


def test_platform_fox_and_unplatformed_online_pvp_project_and_serialize_via_endpoints(db_session):
    factory, user_id = db_session
    internal = "u_0123456789abcdefabcd"
    external_handle = "u_bbbbbbbbbbbbbbbbbbbb"
    with factory() as db:
        user = db.get(models_db.User, user_id)
        user.username = internal
        user.public_username = "公开棋手"
        db.commit()
    repo = UserGameRepository(factory)

    fox = repo.create(
        user_id,
        "(;SZ[19]GC[fox-ai];B[ag])",
        "play_ai",
        player_black=internal,
        player_white="[fox] 绝艺",
        user_color="B",
        platform="fox",
    )
    online_pvp = repo.create(
        user_id,
        "(;SZ[19]GC[online-pvp];B[ah])",
        "play_human",
        player_black=external_handle,
        player_white=internal,
        user_color="W",
        platform=None,
        game_type="pvp_online",
    )
    listed_by_id = {item["id"]: item for item in repo.list(user_id)["items"]}
    for row in (fox, repo.get(fox["id"], user_id), listed_by_id[fox["id"]]):
        assert row["display_player_black"] == "公开棋手"
        assert row["player_black"] == internal
        assert row["display_player_white"] == "[fox] 绝艺"
    for row in (online_pvp, repo.get(online_pvp["id"], user_id), listed_by_id[online_pvp["id"]]):
        assert row["display_player_black"] == external_handle
        assert row["display_player_white"] == "公开棋手"
        assert row["player_white"] == internal

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(user_game_repo=repo)))
    current_user = SimpleNamespace(id=user_id)
    api_listed = {
        item["id"]: item for item in asyncio.run(list_user_games(request=request, current_user=current_user))["items"]
    }
    assert api_listed[fox["id"]]["display_player_black"] == "公开棋手"
    assert api_listed[online_pvp["id"]]["display_player_white"] == "公开棋手"
    api_detail = asyncio.run(get_user_game(game_id=fox["id"], request=request, current_user=current_user))
    assert api_detail["display_player_black"] == "公开棋手"
    assert api_detail["player_black"] == internal


@pytest.mark.parametrize("public_username,expected_owner", [("公开棋手", "公开棋手"), (None, "")])
def test_platform_without_user_color_projects_only_matching_opaque_owner_handle(
    db_session, public_username, expected_owner
):
    factory, user_id = db_session
    internal = "u_0123456789abcdefabcd"
    external_handle = "u_bbbbbbbbbbbbbbbbbbbb"
    with factory() as db:
        user = db.get(models_db.User, user_id)
        user.username = internal
        user.public_username = public_username
        db.commit()
    repo = UserGameRepository(factory)

    legacy_golaxy = repo.create(
        user_id,
        "(;SZ[19]GC[legacy-golaxy-no-color];B[ai])",
        "play_ai",
        player_black="[golaxy] 星皮猴",
        player_white=internal,
        user_color=None,
        platform="golaxy",
    )
    legacy_ogs = repo.create(
        user_id,
        "(;SZ[19]GC[legacy-ogs-no-color];B[aj])",
        "play_human",
        player_black=internal,
        player_white=external_handle,
        user_color=None,
        platform="ogs",
        game_type="pvp_online",
    )
    listed_by_id = {item["id"]: item for item in repo.list(user_id)["items"]}
    for row in (legacy_golaxy, repo.get(legacy_golaxy["id"], user_id), listed_by_id[legacy_golaxy["id"]]):
        assert row["display_player_white"] == expected_owner
        assert row["player_white"] == internal
        assert row["display_player_black"] == "[golaxy] 星皮猴"
    for row in (legacy_ogs, repo.get(legacy_ogs["id"], user_id), listed_by_id[legacy_ogs["id"]]):
        assert row["display_player_black"] == expected_owner
        assert row["player_black"] == internal
        assert row["display_player_white"] == external_handle


def test_new_native_multiplayer_records_keep_both_authoritative_seats(db_session):
    from katrain.web.core.game_repo import GameRepository

    factory, black_id = db_session
    black_handle = "u_0123456789abcdefabcd"
    white_handle = "u_aaaaaaaaaaaaaaaaaaaa"
    with factory() as db:
        black = db.get(models_db.User, black_id)
        black.username = black_handle
        black.public_username = "BlackPublic"
        white = models_db.User(username=white_handle, public_username="WhitePublic", hashed_password="unused")
        db.add(white)
        db.commit()
        white_id = white.id
    sgf = f"(;SZ[19]PB[{black_handle}]PW[{white_handle}]RE[B+R])"
    GameRepository(factory).record_multiplayer_game(
        sgf,
        "B+R",
        "free",
        black_id,
        white_id,
        black_name=black_handle,
        white_name=white_handle,
    )
    rows = UserGameRepository(factory)
    for owner_id, owner_color in ((black_id, "B"), (white_id, "W")):
        listed = rows.list(owner_id)["items"][0]
        detail = rows.get(listed["id"], owner_id)
        for row in (listed, detail):
            assert row["user_color"] == owner_color
            assert row["display_player_black"] == "BlackPublic"
            assert row["display_player_white"] == "WhitePublic"
            assert row["player_black"] == black_handle
            assert row["player_white"] == white_handle
        assert detail["sgf_content"] == sgf


@pytest.mark.parametrize("invalid_id", [True, "1", 0, -1])
def test_native_player_metadata_requires_strict_positive_integer_ids(db_session, invalid_id):
    from katrain.web.core.game_repo import GameRepository

    factory, user_id = db_session
    GameRepository(factory).record_multiplayer_game(
        "(;SZ[19]RE[B+R])",
        "B+R",
        "free",
        invalid_id,
        user_id,
        black_name="Synthetic",
        white_name="testuser",
    )
    with factory() as db:
        records = db.query(models_db.UserGame).all()
        assert len(records) == 1
        assert records[0].player_black_user_id is None
        assert records[0].player_white_user_id == user_id


def test_generic_game_inputs_cannot_write_trusted_player_account_ids(db_session):
    from katrain.web.api.v1.endpoints.user_games import UserGameUpdate

    factory, user_id = db_session
    forged = {"player_black_user_id": user_id, "player_white_user_id": user_id}
    create = UserGameCreate(sgf_content="(;SZ[19])", source="play_human", **forged)
    update = UserGameUpdate(title="Rename", **forged)
    assert not (forged.keys() & create.model_dump().keys())
    assert not (forged.keys() & update.model_dump().keys())
    repo = UserGameRepository(factory)
    saved = repo.create(user_id, "(;SZ[19])", "play_human", **forged)
    with factory() as db:
        row = db.get(models_db.UserGame, saved["id"])
        assert row.player_black_user_id is None
        assert row.player_white_user_id is None


def test_generic_update_cannot_write_trusted_player_account_ids(db_session):
    factory, user_id = db_session
    repo = UserGameRepository(factory)
    saved = repo.create(user_id, "(;SZ[19])", "play_human")
    repo.update(saved["id"], user_id, title="Allowed title", player_black_user_id=user_id, player_white_user_id=user_id)
    with factory() as db:
        row = db.get(models_db.UserGame, saved["id"])
        assert row.title == "Allowed title"
        assert row.player_black_user_id is None
        assert row.player_white_user_id is None
