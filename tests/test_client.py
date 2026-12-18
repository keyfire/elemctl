"""Console API client tests on a stub transport (no network)."""

from __future__ import annotations

import json

import pytest

from elemctl import client as client_module
from elemctl.auth import extract_token
from elemctl.client import ElementClient, apps_summary, extract_assembly_id, sign_in_hint
from elemctl.config import Config
from elemctl.errors import ApiError, ConfigError, TransportError
from tests.conftest import FakeTransport

API = "/console/api/v2"


def test_extract_token_field_order_and_not_implemented():
    assert extract_token({"id_token": "A", "token": "B"}) == "A"
    assert extract_token({"token": "B", "value": "C"}) == "B"
    assert extract_token({"access_token": "Not implemented", "value": "C"}) == "C"
    assert extract_token({"access_token": "real-token"}) == "real-token"
    assert extract_token({"access_token": "Not implemented"}) is None
    assert extract_token({}) is None
    assert extract_token(None) is None


def test_config_no_proxy_reaches_the_real_transport():
    """ElementClient builds its own transport straight from the config - the same way
    tls_verify and ca_file already do - so a no_proxy resolved from a stand's .env has to
    reach it too, or the value Config just worked out has nowhere to take effect."""
    config = Config(
        base_url="https://api.test", client_id="cid", client_secret="secret", no_proxy=True
    )
    client = ElementClient(config)
    assert client._transport._no_proxy is True


def test_hand_built_config_still_lets_the_process_variable_switch_the_proxy_off(monkeypatch):
    """Config(...) built by hand, without from_env, carries no_proxy=False by default - not
    because ELEMCTL_NO_PROXY was read and found unset, but because nothing read it at all.
    ElementClient must not treat that default as a final, resolved "no" and silence the
    process variable underneath it - only Config.from_env's own resolution is final."""
    monkeypatch.setenv("ELEMCTL_NO_PROXY", "1")
    config = Config(base_url="https://api.test", client_id="cid", client_secret="secret")
    client = ElementClient(config)
    assert client._transport._no_proxy is True


def test_token_request_uses_basic_auth(api):
    client, transport = api
    token = client.token()
    assert token == "TOKEN"
    call = transport.calls_to("POST", "/console/sys/token")[0]
    assert call["headers"]["Authorization"].startswith("Basic ")
    assert call["data"] == b"grant_type=client_credentials"


def test_retry_once_on_401(api):
    client, transport = api
    transport.add("GET", f"{API}/applications", status=401)
    transport.add("GET", f"{API}/applications", [{"id": "app-1"}])

    apps = client.list_apps()

    assert apps == [{"id": "app-1"}]
    # The token was requested twice: initially and forcibly after the 401.
    assert len(transport.calls_to("POST", "/console/sys/token")) == 2
    assert len(transport.calls_to("GET", f"{API}/applications")) == 2


def test_the_401_of_a_missing_handler_does_not_renew_the_token(api):
    """A console without a handler for the path answers 401, and a new token changes nothing.

    The text is what tells it from a refused token, and it is read before the token is
    renewed: an old server used to cost a sign-in and a repeated request on every such path.
    """
    client, transport = api
    no_handler = {"error": {
        "code": 16,
        "status": "UNAUTHENTICATED",
        "message": 'Handler of HTTP request "[GET] /v2/applications" in application '
                   '"console" not found.',
    }}
    transport.add("GET", f"{API}/applications", no_handler, status=401)

    with pytest.raises(ApiError) as refusal:
        client.list_apps()

    assert refusal.value.status == 401
    assert len(transport.calls_to("GET", f"{API}/applications")) == 1
    assert len(transport.calls_to("POST", "/console/sys/token")) == 1


def test_the_same_text_as_plain_text_is_recognized_too(api):
    """The console may send the refusal as text rather than JSON; the words decide."""
    client, transport = api
    transport.add(
        "GET", f"{API}/applications", status=401,
        body='Handler of HTTP request "[GET] /v2/applications" not found.'.encode("utf-8"),
    )

    with pytest.raises(ApiError):
        client.list_apps()

    assert len(transport.calls_to("POST", "/console/sys/token")) == 1


def test_get_debug_info_posts_to_actions_debug(api):
    client, transport = api
    transport.add(
        "POST",
        f"{API}/applications/app-1/actions/debug",
        {"debug-token": "T0KEN", "debug-address": "wss://dbg.test:8080"},
    )

    info = client.get_debug_info("app-1")

    assert info == {"debug-token": "T0KEN", "debug-address": "wss://dbg.test:8080"}
    calls = transport.calls_to("POST", f"{API}/applications/app-1/actions/debug")
    assert len(calls) == 1
    # The action carries no request body.
    assert calls[0]["data"] in (None, b"")


def test_find_app_exact_case_insensitive(api):
    client, transport = api
    transport.add(
        "GET",
        f"{API}/applications",
        [
            {"id": "1", "display-name": "Site Dev"},
            {"id": "2", "name": "crm", "publication-context": "apps/crm"},
        ],
    )
    assert client.find_app("SITE DEV")["id"] == "1"
    assert client.find_app("APPS/CRM")["id"] == "2"
    assert client.find_app("site") is None  # a partial match does not count
    assert client.find_app("nope") is None


def test_find_app_skips_deleted(api):
    client, transport = api
    transport.add(
        "GET",
        f"{API}/applications",
        [
            {"id": "old", "display-name": "site", "status": "Deleted"},
            {"id": "live", "display-name": "site", "status": "Running"},
        ],
    )
    # The deleted card is skipped - the live application with the same name is found.
    assert client.find_app("site")["id"] == "live"


def test_find_app_include_deleted_returns_deleted(api):
    client, transport = api
    # The single response is replayed for both find_app calls.
    transport.add(
        "GET",
        f"{API}/applications",
        [{"id": "old", "display-name": "site-old", "status": "DELETED"}],
    )
    # By default a deleted application is not found...
    assert client.find_app("site-old") is None
    # ...and with include_deleted=True the former behaviour is back (status compared case-insensitively).
    assert client.find_app("site-old", include_deleted=True)["id"] == "old"


def test_delete_failed_precondition_hint(api):
    client, transport = api
    transport.add(
        "DELETE",
        f"{API}/applications/app-1",
        {"code": "FAILED_PRECONDITION", "message": "uncommitted changes"},
        status=400,
    )
    with pytest.raises(ApiError) as excinfo:
        client.delete_app("app-1")
    message = str(excinfo.value)
    assert "неопубликованные правки" in message
    assert "панель управления" in message
    assert excinfo.value.status == 400


def test_assemblies_list_normalization(api):
    client, transport = api
    path = f"{API}/projects/p1/assemblies"
    transport.add("GET", path, [{"assembly-version": "1.0-1"}])
    transport.add("GET", path, {"items": [{"assembly-version": "1.0-2"}]})
    transport.add("GET", path, {"assemblies": [{"assembly-version": "1.0-3"}]})

    assert client.list_assemblies("p1") == [{"assembly-version": "1.0-1"}]
    assert client.list_assemblies("p1") == [{"assembly-version": "1.0-2"}]
    assert client.list_assemblies("p1") == [{"assembly-version": "1.0-3"}]


ASSEMBLY_ID = "0a1b2c3d-4e5f-4a6b-8c9d-0e1f2a3b4c5d"


def _assembly_list(transport, project="p1", version="1.0-39", assembly_id=ASSEMBLY_ID):
    transport.add(
        "GET", f"{API}/projects/{project}/assemblies",
        [{"assembly-version": version, "project-version": version, "id": assembly_id}],
    )


def test_assembly_card_is_addressed_by_the_version(api):
    """The card is addressed by the VERSION - that is what the path segment is called.

    The pages used to claim the opposite (a UUID only), and following them left the card
    unreachable: both installations we could reach answer a UUID with a 404 "Assembly with
    version <uuid> not found".
    """
    client, transport = api
    _assembly_list(transport)
    transport.add("GET", f"{API}/projects/p1/assemblies/1.0-39", {"assembly-version": "1.0-39"})

    assert client.get_assembly("p1", "1.0-39") == {"assembly-version": "1.0-39"}
    assert transport.calls_to("GET", f"{API}/projects/p1/assemblies/1.0-39")


def test_assembly_given_by_id_is_addressed_by_its_version(api):
    """An id is an address a caller holds too - builds list prints it, an upload answers with
    it - so it is translated into the version the method takes."""
    client, transport = api
    _assembly_list(transport)
    transport.add("DELETE", f"{API}/projects/p1/assemblies/1.0-39", {"deleted": True})

    assert client.delete_assembly("p1", ASSEMBLY_ID) == {"deleted": True}
    assert transport.calls_to("DELETE", f"{API}/projects/p1/assemblies/1.0-39")
    assert not transport.calls_to("DELETE", f"{API}/projects/p1/assemblies/{ASSEMBLY_ID}")


def test_assembly_falls_back_to_the_id_when_the_version_is_refused(api):
    """An installation that answers a version with a 400 gets the id - the second spelling.

    That 400 ("Version is not a valid UUID") is what our pages described, so an installation
    behaving that way is served rather than declared impossible.
    """
    client, transport = api
    _assembly_list(transport)
    transport.add(
        "GET", f"{API}/projects/p1/assemblies/1.0-39",
        {"message": "Version is not a valid UUID"}, status=400,
    )
    transport.add(
        "GET", f"{API}/projects/p1/assemblies/{ASSEMBLY_ID}", {"assembly-version": "1.0-39"}
    )

    assert client.get_assembly("p1", "1.0-39") == {"assembly-version": "1.0-39"}
    assert transport.calls_to("GET", f"{API}/projects/p1/assemblies/{ASSEMBLY_ID}")


def test_assembly_real_refusal_is_not_retried_away(api):
    """A 500 is the answer, not a misunderstood address: no second spelling, no other error.

    The platform rejects deleting a build while the application created from it is alive.
    Retrying that with another spelling would hand the caller a 404 instead of the reason.
    """
    client, transport = api
    _assembly_list(transport)
    transport.add(
        "DELETE", f"{API}/projects/p1/assemblies/1.0-39",
        {"message": "используется приложением"}, status=500,
    )

    with pytest.raises(ApiError) as excinfo:
        client.delete_assembly("p1", "1.0-39")
    assert excinfo.value.status == 500
    assert not transport.calls_to("DELETE", f"{API}/projects/p1/assemblies/{ASSEMBLY_ID}")


def test_assembly_unknown_id_is_a_config_error(api):
    """An id that is in no card is named as missing, not passed on to become a 404."""
    client, transport = api
    _assembly_list(transport)
    with pytest.raises(ConfigError, match="не найдена"):
        client.get_assembly("p1", "11111111-2222-4333-8444-555555555555")


def test_assembly_unknown_version_is_config_error(api):
    client, transport = api
    transport.add("GET", f"{API}/projects/p1/assemblies", [])
    with pytest.raises(ConfigError, match="не найдена"):
        client.get_assembly("p1", "9.9-99")


def test_latest_assembly_numeric_order(api):
    client, transport = api
    transport.add(
        "GET",
        f"{API}/projects/p1/assemblies",
        [
            {"assembly-version": "1.0-9", "id": "old"},
            {"assembly-version": "1.0-10", "id": "new"},
        ],
    )
    assert client.latest_assembly("p1")["id"] == "new"


def test_latest_assembly_by_base_and_by_created_stamp(api):
    """With a base version the highest counter of that base wins; without one the newest
    created stamp does - an old base keeps the higher counters after a bump."""
    client, transport = api
    assemblies = [
        {"assembly-version": "1.0.1-19023", "id": "old-base", "created": "2026-09-10T12:00:00.000Z"},
        {"assembly-version": "1.0.2-1", "id": "first", "created": "2026-09-10T13:00:00.000Z"},
        {"assembly-version": "1.0.2-2", "id": "second", "created": "2026-09-10T14:00:00.000Z"},
    ]
    for _ in range(3):
        transport.add("GET", f"{API}/projects/p1/assemblies", list(assemblies))
    assert client.latest_assembly("p1", base_version="1.0.2")["id"] == "second"
    assert client.latest_assembly("p1", base_version="1.0.3") is None
    assert client.latest_assembly("p1")["id"] == "second"


def test_extract_assembly_id_order():
    assert extract_assembly_id({"image-id": "i", "assembly-id": "a", "id": "d"}) == "i"
    assert extract_assembly_id({"assembly-id": "a", "id": "d"}) == "a"
    assert extract_assembly_id({"id": "d"}) == "d"
    assert extract_assembly_id({}) is None
    assert extract_assembly_id(None) is None


def test_upload_assembly_names_the_commit_the_way_the_reference_spells_it(api):
    """An upload into a project takes the commit as `commit-id`, and the card keeps it.

    The PascalCase CommitId the client once sent is not a parameter of the method, and the
    server ignored it. The kebab-case one the reference lists lands on the assembly card.
    The branch, the message and the modified flag the reference lists too are not sent:
    the server shows none of them on the card, and modified=1 is refused with a 500.
    """
    client, transport = api
    transport.add("POST", f"{API}/projects/p1/assemblies", {"image-id": "asm-1"})

    response = client.upload_assembly(
        b"PK-data", project_id="p1", space_id="s1", commit_id="0123abcd"
    )

    assert response == {"image-id": "asm-1"}
    call = transport.calls_to("POST", f"{API}/projects/p1/assemblies")[0]
    assert "space-id=s1" in call["query"]
    assert "commit-id=0123abcd" in call["query"]
    for absent in ("branch", "Branch", "message", "modified", "CommitId"):
        assert absent not in call["query"]
    assert call["data"] == b"PK-data"
    assert call["headers"]["Content-Type"] == "application/octet-stream"


def test_an_upload_that_creates_a_project_sends_no_commit(api):
    """Creating a project documents no commit parameter, so none is sent there."""
    client, transport = api
    transport.add("POST", f"{API}/projects", {"image-id": "asm-1"})

    client.upload_assembly(b"PK-data", commit_id="0123abcd")

    assert "commit" not in transport.calls_to("POST", f"{API}/projects")[0]["query"]


def test_an_upload_into_a_project_names_the_space_the_way_the_server_reads_it(api):
    """`space-id`, as the reference spells it, and not the PascalCase SpaceId.

    Checked live on an upload into a project: `space-id=<not a uuid>` is refused with a
    400 and an unknown space with a 404, so the server reads that spelling, while
    `SpaceId=<not a uuid>` went through with a 201 - it is not read at all.
    """
    client, transport = api
    transport.add("POST", f"{API}/projects/p1/assemblies", {"image-id": "asm-1"})

    client.upload_assembly(b"PK-data", project_id="p1", space_id="s1")

    query = transport.calls_to("POST", f"{API}/projects/p1/assemblies")[0]["query"]
    assert "space-id=s1" in query
    assert "SpaceId" not in query


def test_a_new_project_goes_into_its_space_by_the_path(api):
    """POST /projects reads a space in neither spelling, so the space goes into the path.

    A new project uploaded with `space-id=<not a uuid>` was created all the same, while
    POST /spaces/{space-id}/projects, the method the reference documents for a project in a
    space, answers an unknown space with a 404. The answer has the shape POST /projects
    gives: the build in `image-id`, the project in `artifact`.
    """
    client, transport = api
    transport.add(
        "POST", f"{API}/spaces/s1/projects",
        {"name": "1.0-1", "image-id": "asm-1", "artifact": {"artifact-id": "p9"}},
    )

    response = client.upload_assembly(b"PK-data", space_id="s1", commit_id="0123abcd")

    assert extract_assembly_id(response) == "asm-1"
    call = transport.calls_to("POST", f"{API}/spaces/s1/projects")[0]
    assert call["query"] == ""
    assert call["data"] == b"PK-data"
    assert not transport.calls_to("POST", f"{API}/projects")


def test_an_upload_with_neither_a_project_nor_a_space_goes_to_projects(api):
    client, transport = api
    transport.add("POST", f"{API}/projects", {"image-id": "asm-1"})

    client.upload_assembly(b"PK-data")

    assert transport.calls_to("POST", f"{API}/projects")[0]["query"] == ""


def test_an_upload_without_a_commit_sends_no_empty_parameter(api):
    client, transport = api
    transport.add("POST", f"{API}/projects/p1/assemblies", {"image-id": "asm-1"})

    client.upload_assembly(b"PK-data", project_id="p1", commit_id="")

    assert "commit" not in transport.calls_to("POST", f"{API}/projects/p1/assemblies")[0]["query"]


def test_upload_without_project_creates_new_project(api):
    client, transport = api
    transport.add("POST", f"{API}/projects", {"id": "p-new"})
    response = client.upload_assembly(b"PK-data")
    assert response == {"id": "p-new"}


def test_update_branch_optimistic_locking_and_merge(api):
    client, transport = api
    transport.add(
        "GET",
        f"{API}/branches/b1",
        {
            "name": "dev",
            "kind": "development",
            "deletion-mark": False,
            "version-stamp": "stamp-42",
            "project": {"id": "p1", "name": "proj"},
            "source-branch": {"id": "b0", "name": "main"},
            "application": {"id": "app-1", "display-name": "х"},
        },
    )
    transport.add("PUT", f"{API}/branches/b1", {"ok": True})

    client.merge_branch("b1")

    call = transport.calls_to("PUT", f"{API}/branches/b1")[0]
    body = json.loads(call["data"].decode("utf-8"))
    assert body["version-stamp"] == "stamp-42"
    assert body["name"] == "dev"
    assert body["kind"] == "development"
    assert body["deletion-mark"] is False
    # References are collapsed down to {"id": ...}.
    assert body["source-branch"] == {"id": "b0"}
    assert body["application"] == {"id": "app-1"}
    assert body["write-parameters"] == {"merge": True}
    # The project field is not part of the PUT body.
    assert "project" not in body


def test_list_app_tasks_client_side_filter(api):
    client, transport = api
    transport.add(
        "GET",
        f"{API}/tasks/application-tasks",
        [
            {"id": "t1", "application-id": "app-1", "status": "Done"},
            {"id": "t2", "application-id": "app-2", "status": "Error"},
        ],
    )
    tasks = client.list_app_tasks("app-2")
    assert [t["id"] for t in tasks] == ["t2"]


def test_api_error_details_serializable(api):
    client, transport = api
    transport.add("GET", f"{API}/applications/x", {"message": "нет такого"}, status=404)
    with pytest.raises(ApiError) as excinfo:
        client.get_app("x")
    payload = excinfo.value.to_dict()
    json.dumps(payload, ensure_ascii=False)  # must not raise
    assert payload["status"] == 404
    assert "нет такого" in payload["error"]


def _error_card(app_id="app-1"):
    return {"id": app_id, "status": "Error", "error": "Неизвестная ошибка. Обратитесь к администратору"}


def test_wait_app_ready_reports_task_errors(api):
    """Status Error: the platform's generic text is enriched with the task errors.

    That is the very reason the method exists - the compilation details live in the task
    alone, and without them the cause has to be dug out of the server logs.
    """
    client, transport = api
    transport.add("GET", f"{API}/applications/app-1", _error_card())
    transport.add("GET", f"{API}/tasks/application-tasks", [
        {"application-id": "app-1", "status": "Completed", "error-message": "", "operation-type": "X"},
        {
            "application-id": "app-1",
            "status": "Failed",
            "operation-type": "CreateApplication",
            "error-message": 'Ошибка создания приложения: acme/Проект/Форма.yaml [22:27]: Тип "Х" не виден',
        },
        {"application-id": "other", "status": "Failed", "error-message": "чужая задача"},
    ])

    with pytest.raises(ApiError) as excinfo:
        client.wait_app_ready("app-1")

    message = str(excinfo.value)
    assert "Неизвестная ошибка" in message
    assert "CreateApplication" in message and "[22:27]" in message
    assert "чужая задача" not in message


def test_wait_app_ready_survives_unavailable_tasks(api):
    """Diagnostics are optional: a failing task request does not replace the original error."""
    client, transport = api
    transport.add("GET", f"{API}/applications/app-1", _error_card())
    transport.add("GET", f"{API}/tasks/application-tasks", {"message": "нет доступа"}, status=403)

    with pytest.raises(ApiError) as excinfo:
        client.wait_app_ready("app-1")
    assert "Неизвестная ошибка" in str(excinfo.value)


def test_list_app_tasks_reads_again_after_a_broken_connection(api):
    """The task list carries the tasks of every application, and it is the read that breaks.

    A dropped connection there ended a whole wait with a network error, while the application
    was being created all the same. A broken read is made again.
    """
    client, transport = api
    path = f"{API}/tasks/application-tasks"
    transport.add("GET", path, error=TransportError("соединение оборвалось"))
    transport.add("GET", path, [{"application-id": "app-1", "status": "Completed"}])

    assert client.list_app_tasks("app-1") == [{"application-id": "app-1", "status": "Completed"}]
    assert len(transport.calls_to("GET", path)) == 2


def test_list_app_tasks_gives_up_after_the_last_attempt(api):
    client, transport = api
    path = f"{API}/tasks/application-tasks"
    transport.add("GET", path, error=TransportError("соединение оборвалось"))

    with pytest.raises(TransportError):
        client.list_app_tasks("app-1")
    assert len(transport.calls_to("GET", path)) == client_module.READ_ATTEMPTS


def test_an_answer_of_the_platform_is_not_read_again(api):
    """Only a broken connection is repeated: an error status is an answer."""
    client, transport = api
    path = f"{API}/tasks/application-tasks"
    transport.add("GET", path, {"message": "нет доступа"}, status=403)

    with pytest.raises(ApiError):
        client.list_app_tasks("app-1")
    assert len(transport.calls_to("GET", path)) == 1


def test_wait_app_ready_takes_a_broken_poll_for_a_missed_one(api):
    """The application is being created whatever happens to one read of its card."""
    client, transport = api
    card = f"{API}/applications/app-1"
    transport.add("GET", card, error=TransportError("соединение оборвалось"))
    transport.add("GET", card, {"id": "app-1", "status": "Running", "uri": "https://host/app"})
    lines = []

    assert client.wait_app_ready("app-1", log=lines.append)["status"] == "Running"
    assert any("соединение оборвалось" in line for line in lines)


def test_wait_app_ready_gives_up_on_broken_polls_when_the_time_is_up(api):
    client, transport = api
    transport.add("GET", f"{API}/applications/app-1", error=TransportError("соединение оборвалось"))

    with pytest.raises(TransportError):
        client.wait_app_ready("app-1", timeout=0)


def test_ensure_running_takes_a_broken_poll_for_a_missed_one(api):
    """A deploy waits for the application after the apply, and one dropped read ended it."""
    client, transport = api
    card = f"{API}/applications/app-1"
    transport.add("GET", card, error=TransportError("соединение оборвалось"))
    transport.add("GET", card, {"id": "app-1", "status": "Running"})
    lines = []

    assert client.ensure_running("app-1", log=lines.append)["status"] == "Running"
    assert any("соединение оборвалось" in line for line in lines)


def test_wait_app_status_gives_up_on_broken_polls_when_the_time_is_up(api):
    client, transport = api
    transport.add("GET", f"{API}/applications/app-1", error=TransportError("соединение оборвалось"))

    with pytest.raises(TransportError):
        client.wait_app_status("app-1", {"Running"}, timeout=0)


def test_wait_app_deleted_takes_a_broken_poll_for_a_missed_one(api):
    """The probe cleans up after itself, and one dropped read left its build behind."""
    client, transport = api
    card = f"{API}/applications/app-1"
    transport.add("GET", card, error=TransportError("соединение оборвалось"))
    transport.add("GET", card, {"message": "application not found"}, status=404)
    lines = []

    assert client.wait_app_deleted("app-1", log=lines.append) is True
    assert any("соединение оборвалось" in line for line in lines)


def test_wait_app_deleted_gives_up_on_broken_polls_when_the_time_is_up(api):
    """A card still there when the time is up is an answer, False.

    After a read that broke off, the state of the card is unknown, so its failure is the answer.
    """
    client, transport = api
    transport.add("GET", f"{API}/applications/app-1", error=TransportError("соединение оборвалось"))

    with pytest.raises(TransportError):
        client.wait_app_deleted("app-1", timeout=0)


def test_a_broken_task_read_does_not_replace_the_error_status(api):
    """The details of an Error status are optional: a network failure must not take its place."""
    client, transport = api
    transport.add("GET", f"{API}/applications/app-1", _error_card())
    transport.add("GET", f"{API}/tasks/application-tasks", error=TransportError("обрыв"))

    with pytest.raises(ApiError) as excinfo:
        client.wait_app_ready("app-1")
    assert "Неизвестная ошибка" in str(excinfo.value)


def test_failed_task_messages_skips_empty_and_successful(api):
    client, transport = api
    transport.add("GET", f"{API}/tasks/application-tasks", [
        {"application-id": "app-1", "status": "Failed", "error-message": "  "},
        {"application-id": "app-1", "status": "Completed", "error-message": "не ошибка"},
        {"application-id": "app-1", "status": "Error", "error-message": "первая"},
        {"application-id": "app-1", "status": "Failed", "error-message": "вторая", "operation-type": "Op"},
    ])
    # Freshest first: the platform returns tasks in the order they appeared.
    assert client.failed_task_messages("app-1") == ["Op: вторая", "первая"]


def test_token_cached_in_file(tmp_path):
    """A second client sharing the cache does not fetch the token again."""
    cache_dir = tmp_path / "cache"
    config = Config(base_url="https://api.test", client_id="cid", client_secret="s", timeout=5.0)

    first_transport = FakeTransport()
    first_transport.add("POST", "/console/sys/token", {"token": "T1"})
    first = ElementClient(config, transport=first_transport, token_cache_dir=cache_dir)
    assert first.token() == "T1"

    second_transport = FakeTransport()  # no token route: a request would be an error
    second = ElementClient(config, transport=second_transport, token_cache_dir=cache_dir)
    assert second.token() == "T1"
    assert second_transport.calls == []


# -- application list filter -------------------------------------------------------


def test_list_apps_filters_by_substring_on_the_client(api):
    """name is a case-insensitive substring; the filter is applied client-side.

    The platform ignores the name query parameter and returns the full list
    (verified with a live call), so the request goes out with no query at all.
    """
    client, transport = api
    transport.add(
        "GET",
        f"{API}/applications",
        [
            {"id": "1", "name": "crm-dev"},
            {"id": "2", "display-name": "Crm-Portal"},
            {"id": "3", "name": "warehouse-dev"},
            {"id": "4", "publication-context": "apps/crm-demo"},
        ],
    )
    assert [app["id"] for app in client.list_apps(name="CRM")] == ["1", "2", "4"]
    assert transport.calls_to("GET", f"{API}/applications")[0]["query"] == ""


def test_list_apps_without_name_returns_everything(api):
    client, transport = api
    transport.add("GET", f"{API}/applications", [{"id": "1"}, {"id": "2"}])
    assert len(client.list_apps()) == 2


# -- resolving an application by name -----------------------------------------------


def test_resolve_app_id_uuid_passes_through_without_requests(api):
    client, transport = api
    uuid = "12345678-1234-1234-1234-123456789abc"
    # The transport has no /applications route: any request would raise AssertionError.
    assert client.resolve_app_id(uuid) == uuid
    assert transport.calls_to("GET", f"{API}/applications") == []


def test_resolve_app_id_by_exact_name(api):
    client, transport = api
    transport.add(
        "GET",
        f"{API}/applications",
        [
            {"id": "old", "display-name": "site-x", "status": "Deleted"},
            {"id": "live", "display-name": "Site-X", "status": "Running"},
        ],
    )
    # An exact, case-insensitive name; a deleted application with the same name is no obstacle.
    assert client.resolve_app_id("site-x") == "live"


def test_resolve_app_id_unknown_name_is_config_error(api):
    client, transport = api
    transport.add("GET", f"{API}/applications", [{"id": "1", "name": "crm"}])
    with pytest.raises(ConfigError) as excinfo:
        client.resolve_app_id("nope")
    assert "nope" in str(excinfo.value)


def test_resolve_app_id_ambiguous_name_is_config_error(api):
    """Several matches - an error listing the ids: delete must never guess which one is meant."""
    client, transport = api
    transport.add(
        "GET",
        f"{API}/applications",
        [
            {"id": "a1", "name": "site", "status": "Running"},
            {"id": "a2", "display-name": "site", "status": "Stopped"},
        ],
    )
    with pytest.raises(ConfigError) as excinfo:
        client.resolve_app_id("site")
    message = str(excinfo.value)
    assert "a1" in message and "a2" in message


# -- Error as a terminal status for the waits ----------------------------------------


def _failed_compile_task(app_id="app-1"):
    return {
        "application-id": app_id,
        "status": "Failed",
        "operation-type": "UpdateApplication",
        "error-message": "acme/crm/Форма.yaml [10:5]: Тип \"Х\" не виден",
    }


def test_ensure_running_stops_immediately_on_error_status(api):
    """A steady Error after the apply - an immediate error carrying the task texts.

    ensure_running used to try to stop such an application and waited for Stopped
    until the full timeout (180 s), even though Error never turns into Stopped.
    """
    client, transport = api
    transport.add("GET", f"{API}/applications/app-1", _error_card())
    transport.add("GET", f"{API}/tasks/application-tasks", [_failed_compile_task()])
    client._sleep = lambda seconds: pytest.fail("ожиданий быть не должно: Error стабилен")

    with pytest.raises(ApiError) as excinfo:
        client.ensure_running("app-1")

    message = str(excinfo.value)
    assert "Error" in message and "[10:5]" in message
    # Neither the stop nor the start was ever reached.
    assert transport.calls_to("PUT", f"{API}/applications/app-1/status/stop") == []
    assert transport.calls_to("PUT", f"{API}/applications/app-1/status/start") == []


def test_a_wait_for_a_stable_status_does_not_take_unknown_for_one(api):
    """`UNKNOWN` was met live on an application whose database files were gone.

    Such an application could be neither started nor deleted, so nothing is known to follow
    from the status: it is not stable, a wait runs out its timeout on it, and the timeout names
    the status rather than a vague "transitional" one.
    """
    client, transport = api
    transport.add("GET", f"{API}/applications/app-1", {"id": "app-1", "status": "UNKNOWN"})

    with pytest.raises(ApiError) as excinfo:
        client.wait_app_stable("app-1", timeout=0)

    assert "UNKNOWN" in str(excinfo.value)
    assert transport.calls_to("PUT", f"{API}/applications/app-1/status/stop") == []


class _Clock:
    """A clock the waits read, moved forward by the sleeps they take."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_a_deploy_on_an_application_stuck_in_unknown_stops_after_a_minute(api):
    """An application without its database stays UNKNOWN for good.

    ensure_running used to wait the whole START_TIMEOUT, five minutes, for a stable status
    before it named UNKNOWN. The status gets a minute in a row of its own now, and the error
    says what it means rather than calling the status transitional.
    """
    client, transport = api
    clock = _Clock()
    client._clock = clock
    client._sleep = clock.sleep
    for _ in range(7):
        transport.add("GET", f"{API}/applications/app-1", {"id": "app-1", "status": "UNKNOWN"})
    # An eighth read is past the minute: the wait should have stopped by then.
    transport.add(
        "GET", f"{API}/applications/app-1", error=AssertionError("ожидание пережило минуту")
    )

    with pytest.raises(ApiError) as excinfo:
        client.ensure_running("app-1")

    message = str(excinfo.value)
    assert "UNKNOWN" in message and "60 с подряд" in message and "база" in message
    assert clock.now == client_module.UNKNOWN_TIMEOUT < client_module.START_TIMEOUT
    # Read at 0, 10, ..., 60 seconds: seven reads rather than thirty-one.
    assert len(transport.calls_to("GET", f"{API}/applications/app-1")) == 7
    assert transport.calls_to("PUT", f"{API}/applications/app-1/status/stop") == []
    assert transport.calls_to("PUT", f"{API}/applications/app-1/status/start") == []


def test_unknown_that_moves_on_within_its_minute_lets_the_wait_go_on(api):
    """No evidence says UNKNOWN is always final, so a passing one is waited through."""
    client, transport = api
    clock = _Clock()
    client._clock = clock
    client._sleep = clock.sleep
    for _ in range(5):
        transport.add("GET", f"{API}/applications/app-1", {"id": "app-1", "status": "UNKNOWN"})
    transport.add("GET", f"{API}/applications/app-1", {"id": "app-1", "status": "Running"})

    card = client.wait_app_stable("app-1")

    assert card["status"] == "Running"
    assert clock.now == 50


def test_the_minute_of_unknown_counts_in_a_row(api):
    """A status between two spells of UNKNOWN starts its minute afresh."""
    client, transport = api
    clock = _Clock()
    client._clock = clock
    client._sleep = clock.sleep
    unknown = {"id": "app-1", "status": "UNKNOWN"}
    for status in ["UNKNOWN"] * 5 + ["Updating"] + ["UNKNOWN"] * 5 + ["Stopped"]:
        transport.add("GET", f"{API}/applications/app-1", {**unknown, "status": status})

    card = client.wait_app_stable("app-1")

    assert card["status"] == "Stopped"
    assert clock.now == 110  # 50 + 50 s of UNKNOWN, neither spell reaching the minute


def test_a_new_application_stuck_in_unknown_stops_after_a_minute(api):
    """The wait for a created application kept the whole READY_TIMEOUT, ten minutes, on
    UNKNOWN - create --wait and the probe wait there, and the minute rule had passed it by."""
    client, transport = api
    clock = _Clock()
    client._clock = clock
    client._sleep = clock.sleep
    for _ in range(7):
        transport.add("GET", f"{API}/applications/app-1", {"id": "app-1", "status": "UNKNOWN"})
    transport.add(
        "GET", f"{API}/applications/app-1", error=AssertionError("ожидание пережило минуту")
    )

    with pytest.raises(ApiError) as excinfo:
        client.wait_app_ready("app-1")

    message = str(excinfo.value)
    assert "60 с подряд в статусе UNKNOWN, статуса Running/Stopped дальше не ждем" in message
    assert clock.now == client_module.UNKNOWN_TIMEOUT < client_module.READY_TIMEOUT
    assert len(transport.calls_to("GET", f"{API}/applications/app-1")) == 7


def test_unknown_that_moves_on_lets_a_new_application_become_ready(api):
    client, transport = api
    clock = _Clock()
    client._clock = clock
    client._sleep = clock.sleep
    for status in ["Initializing"] * 3 + ["UNKNOWN"] * 5 + ["Initializing", "UNKNOWN"]:
        transport.add("GET", f"{API}/applications/app-1", {"id": "app-1", "status": status})
    transport.add(
        "GET", f"{API}/applications/app-1",
        {"id": "app-1", "status": "Running", "uri": "https://stand.test/applications/demo-app"},
    )

    card = client.wait_app_ready("app-1")

    assert card["status"] == "Running"
    assert clock.now == 100


def test_a_zero_minute_refuses_unknown_on_the_first_read(api):
    client, transport = api
    transport.add("GET", f"{API}/applications/app-1", {"id": "app-1", "status": "UNKNOWN"})
    client._sleep = lambda seconds: pytest.fail("ожиданий быть не должно")

    with pytest.raises(ApiError) as excinfo:
        client.wait_app_status("app-1", {"Running"}, timeout=300, unknown_timeout=0)

    assert "UNKNOWN" in str(excinfo.value)
    assert len(transport.calls_to("GET", f"{API}/applications/app-1")) == 1


def test_wait_app_status_error_carries_task_details(api):
    client, transport = api
    transport.add("GET", f"{API}/applications/app-1", _error_card())
    transport.add("GET", f"{API}/tasks/application-tasks", [_failed_compile_task()])

    with pytest.raises(ApiError) as excinfo:
        client.wait_app_status("app-1", {"Stopped"}, timeout=30)

    message = str(excinfo.value)
    assert "Error" in message and "[10:5]" in message


def test_retry_once_on_a_400_that_rejects_the_token(api):
    """A rejected token comes back as 400, not 401.

    The server answers error_code=invalid_request with the reason in
    error_description ("JWT strings must contain exactly 2 period characters",
    "Unable to verify RSA signature ..."). The refresh-and-retry used to watch only
    for 401, so a token the server had rejected survived its whole TTL in the cache
    file and the cure was written down as deleting that file by hand.
    """
    client, transport = api
    transport.add(
        "GET",
        f"{API}/applications",
        {
            "error_code": "invalid_request",
            "error_description": "JWT strings must contain exactly 2 period characters. Found: 0",
        },
        status=400,
    )
    transport.add("GET", f"{API}/applications", [{"id": "app-1"}])

    apps = client.list_apps()

    assert apps == [{"id": "app-1"}]
    assert len(transport.calls_to("POST", "/console/sys/token")) == 2


def test_an_ordinary_400_is_not_retried(api):
    """A bad request must not send us after a new token: the description says nothing about a token."""
    client, transport = api
    transport.add(
        "GET",
        f"{API}/applications",
        {"error_code": "invalid_request", "error_description": "name must not be empty"},
        status=400,
    )

    with pytest.raises(ApiError):
        client.list_apps()

    assert len(transport.calls_to("POST", "/console/sys/token")) == 1
    assert len(transport.calls_to("GET", f"{API}/applications")) == 1


# --- The way into a freshly created application ---------------------------------


def test_sign_in_hint_names_the_address_and_the_account():
    """The hint answers both questions of a fresh stand: where and as whom."""
    hint = sign_in_hint({"id": "app-1", "uri": "https://host/apps/crm-dev"})

    assert hint["url"] == "https://host/apps/crm-dev"
    assert hint["account"] == "control-panel"
    assert "https://host/apps/crm-dev" in hint["hint"]


def test_sign_in_hint_warns_that_accounts_used_elsewhere_do_not_work_here():
    """The note is the part that saves the hours: accounts used elsewhere do not work.

    Connecting the user list of another application and enabling the local
    sign-in look like a fix and are not one - a new application has no
    account service of its own.
    """
    note = sign_in_hint({"uri": "https://host/apps/crm-dev"})["note"]

    assert "другие приложения" in note
    assert "https://host/apps/crm-dev" not in note  # the note is about the accounts, not the address


def test_sign_in_hint_does_not_invent_an_address():
    """An application that is still starting has no uri: the address is None, not a guess."""
    for card in ({"id": "app-1"}, {"id": "app-1", "uri": ""}, {"id": "app-1", "uri": "   "}, None):
        hint = sign_in_hint(card)
        assert hint["url"] is None, card
        assert hint["account"] == "control-panel", card
        assert "apps get" in hint["hint"], card  # where the address comes from later


# -- an apply against a busy application ---------------------------------------


def _busy(message="Application app-1 is busy"):
    return json.dumps({"message": message}).encode("utf-8")


def test_apply_build_waits_out_a_busy_application(api):
    client, transport = api
    transport.add("POST", f"{API}/applications/app-1/project/update", status=404, body=_busy())
    transport.add("POST", f"{API}/applications/app-1/project/update", {"task-id": "t-1"})
    lines = []

    response = client.apply_build("app-1", image_id="asm-1", log=lines.append)

    assert response == {"task-id": "t-1"}
    assert len(transport.calls_to("POST", f"{API}/applications/app-1/project/update")) == 2
    # The wait is announced once and its end is announced too: a deploy that stalls
    # for minutes must say what it is waiting for.
    assert any("занято" in line for line in lines)
    assert any("освободилось" in line for line in lines)


def test_apply_build_gives_up_on_a_busy_application_after_the_timeout(api):
    client, transport = api
    transport.add("POST", f"{API}/applications/app-1/project/update", status=404, body=_busy())

    with pytest.raises(ApiError):
        client.apply_build("app-1", image_id="asm-1", busy_timeout=0)

    # Exactly one attempt: busy_timeout=0 makes the first refusal final.
    assert len(transport.calls_to("POST", f"{API}/applications/app-1/project/update")) == 1


def test_apply_build_does_not_retry_a_missing_application(api):
    client, transport = api
    transport.add(
        "POST",
        f"{API}/applications/app-9/project/update",
        status=404,
        body=json.dumps({"message": "Application app-9 not found"}).encode("utf-8"),
    )

    with pytest.raises(ApiError):
        client.apply_build("app-9", image_id="asm-1")

    # A 404 without the busy wording is the application really being absent -
    # retrying it would burn the whole timeout for nothing.
    assert len(transport.calls_to("POST", f"{API}/applications/app-9/project/update")) == 1


def test_apply_build_recognizes_the_russian_wording_of_busy(api):
    client, transport = api
    transport.add(
        "POST",
        f"{API}/applications/app-1/project/update",
        status=404,
        body=_busy("Приложение app-1 занято"),
    )
    transport.add("POST", f"{API}/applications/app-1/project/update", {"task-id": "t-2"})

    assert client.apply_build("app-1", image_id="asm-1") == {"task-id": "t-2"}
    assert len(transport.calls_to("POST", f"{API}/applications/app-1/project/update")) == 2


# -- listing applications by status --------------------------------------------


APPS_PAGE = [
    {"id": "1", "name": "crm-dev", "status": "Running"},
    {"id": "2", "name": "crm-old", "status": "Deleted"},
    {"id": "3", "name": "shop-dev", "status": "Stopped"},
    {"id": "4", "name": "probe-1", "status": "Deleted"},
]


def test_list_apps_filters_by_status(api):
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    assert [app["id"] for app in client.list_apps(status="Running")] == ["1"]


def test_list_apps_status_filter_is_case_insensitive_and_takes_several(api):
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    apps = client.list_apps(status="running, stopped")

    assert [app["id"] for app in apps] == ["1", "3"]


def test_list_apps_combines_the_name_and_the_status_filters(api):
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    assert [app["id"] for app in client.list_apps(name="crm", status="Deleted")] == ["2"]


def test_list_apps_without_a_status_returns_the_live_ones(api):
    """No status asked for is not "everything": the deleted ones stay out."""
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    assert [app["id"] for app in client.list_apps()] == ["1", "3"]


# -- the deleted applications and the counters ------------------------------------


def test_list_apps_hides_the_deleted_ones_by_default(api):
    """The platform keeps deleted applications in the list under the Deleted status,
    and a stand a few months old carries hundreds of them against a handful of live
    ones. The request goes out with no query: the filter is the client's."""
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    assert [app["id"] for app in client.list_apps()] == ["1", "3"]
    assert transport.calls_to("GET", f"{API}/applications")[0]["query"] == ""


def test_list_apps_include_deleted_brings_the_full_list_back(api):
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    assert [app["id"] for app in client.list_apps(include_deleted=True)] == ["1", "2", "3", "4"]


def test_list_apps_shows_the_deleted_ones_when_the_status_asks_for_them(api):
    """A filter that answers with nothing is worse than no filter: asking for the
    Deleted status by name is asking for the deleted applications."""
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    assert [app["id"] for app in client.list_apps(status="deleted")] == ["2", "4"]


def test_list_apps_counted_says_how_many_were_answered_and_shown(api):
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    listing = client.list_apps_counted()

    assert [app["id"] for app in listing["items"]] == ["1", "3"]
    assert (listing["total"], listing["live"], listing["shown"]) == (4, 2, 2)


def test_list_apps_counted_keeps_the_total_of_the_whole_answer(api):
    """A name filter narrows what is shown; total and live stay the numbers of the
    platform answer - that is what "N of M" is counted against."""
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    listing = client.list_apps_counted(name="crm")

    assert [app["id"] for app in listing["items"]] == ["1"]
    assert (listing["total"], listing["live"], listing["shown"]) == (4, 2, 1)


def test_apps_summary_names_the_live_ones_and_the_whole_answer(api):
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    assert apps_summary(client.list_apps_counted()) == "живых 2 из 4"


def test_apps_summary_adds_the_shown_count_when_it_differs(api):
    """With a filter of its own - or with the deleted ones asked for - the number
    shown is not the number of live applications, and the line says both."""
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    assert apps_summary(client.list_apps_counted(name="crm")) == "живых 2 из 4, показано 1"
    assert (
        apps_summary(client.list_apps_counted(include_deleted=True))
        == "живых 2 из 4, показано 4"
    )


def test_find_app_still_reaches_the_deleted_ones(api):
    """find_app filters the deleted ones itself: hidden by default, found with the
    flag. Had it been left asking list_apps the plain way, its include_deleted
    would have promised what the list had already dropped."""
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    assert client.find_app("crm-old") is None
    assert client.find_app("crm-old", include_deleted=True)["id"] == "2"


def test_resolve_app_id_still_reaches_the_deleted_ones(api):
    client, transport = api
    transport.add("GET", f"{API}/applications", APPS_PAGE)

    assert client.resolve_app_id("crm-old", include_deleted=True) == "2"


# -- project list filters --------------------------------------------------------


PROJECTS_PAGE = [
    {"id": "p1", "name": "crm", "deleted": False},
    {"id": "p2", "name": "crm-old", "deleted": True},
    {"id": "p3", "presentation": "Shop CRM", "deleted": False},
    {"id": "p4", "name": "warehouse"},
]


def test_list_projects_hides_the_deleted_ones_by_default(api):
    """The platform keeps deleted projects in the list under a flag; a stand a few
    months old carries hundreds of them against a handful of live ones. The request
    goes out with no query: the filter is the client's."""
    client, transport = api
    transport.add("GET", f"{API}/projects", PROJECTS_PAGE)

    assert [project["id"] for project in client.list_projects()] == ["p1", "p3", "p4"]
    assert transport.calls_to("GET", f"{API}/projects")[0]["query"] == ""


def test_list_projects_include_deleted_brings_the_full_list_back(api):
    client, transport = api
    transport.add("GET", f"{API}/projects", PROJECTS_PAGE)

    assert len(client.list_projects(include_deleted=True)) == 4


def test_list_projects_filters_by_substring_on_the_client(api):
    """name is a case-insensitive substring over the name and the presentation."""
    client, transport = api
    transport.add("GET", f"{API}/projects", PROJECTS_PAGE)

    assert [project["id"] for project in client.list_projects(name="CRM")] == ["p1", "p3"]


def test_list_projects_combines_the_name_filter_with_include_deleted(api):
    client, transport = api
    transport.add("GET", f"{API}/projects", PROJECTS_PAGE)

    projects = client.list_projects(name="crm", include_deleted=True)

    assert [project["id"] for project in projects] == ["p1", "p2", "p3"]


# -- application conversion ------------------------------------------------------


def test_convert_app_sends_empty_post(api):
    client, transport = api
    transport.add("POST", f"{API}/applications/app-1/status/convert", None, status=204)

    result = client.convert_app("app-1")

    assert result is None
    calls = transport.calls_to("POST", f"{API}/applications/app-1/status/convert")
    assert len(calls) == 1
    assert calls[0]["data"] in (None, b"")


def test_convert_app_propagates_api_error(api):
    client, transport = api
    transport.add(
        "POST",
        f"{API}/applications/app-1/status/convert",
        {"message": "application is busy"},
        status=409,
    )

    with pytest.raises(ApiError) as excinfo:
        client.convert_app("app-1")

    assert excinfo.value.status == 409
    assert "application is busy" in str(excinfo.value)


def test_wait_app_converted_waits_out_needs_conversion_to_stopped(api):
    client, transport = api
    clock = _Clock()
    client._clock = clock
    client._sleep = clock.sleep
    logs = []
    for status in ("NeedsConversion", "Converting", "Stopped"):
        transport.add("GET", f"{API}/applications/app-1", {"id": "app-1", "status": status})

    card = client.wait_app_converted("app-1", log=logs.append)

    assert card == {"id": "app-1", "status": "Stopped"}
    assert clock.now == 20
    assert any("NeedsConversion" in line for line in logs)
    assert any("Converting" in line for line in logs)


def test_wait_app_converted_accepts_running_status(api):
    client, transport = api
    clock = _Clock()
    client._clock = clock
    client._sleep = clock.sleep
    transport.add("GET", f"{API}/applications/app-1", {"id": "app-1", "status": "NeedsConversion"})
    transport.add("GET", f"{API}/applications/app-1", {"id": "app-1", "status": "Running"})

    card = client.wait_app_converted("app-1")

    assert card == {"id": "app-1", "status": "Running"}
    assert clock.now == 10


def test_wait_app_converted_stops_immediately_on_error(api):
    client, transport = api
    client._sleep = lambda seconds: pytest.fail("waiting should stop on Error")
    transport.add("GET", f"{API}/applications/app-1", _error_card())
    transport.add("GET", f"{API}/tasks/application-tasks", [_failed_compile_task()])

    with pytest.raises(ApiError) as excinfo:
        client.wait_app_converted("app-1")

    assert "Error" in str(excinfo.value)
    assert "[10:5]" in str(excinfo.value)


def test_wait_app_converted_times_out_in_needs_conversion(api):
    client, transport = api
    clock = _Clock()
    client._clock = clock
    client._sleep = clock.sleep
    for _ in range(4):
        transport.add(
            "GET", f"{API}/applications/app-1", {"id": "app-1", "status": "NeedsConversion"}
        )

    with pytest.raises(ApiError) as excinfo:
        client.wait_app_converted("app-1", timeout=20, poll=10)

    assert "NeedsConversion" in str(excinfo.value)
    assert "Running/Stopped" in str(excinfo.value)
