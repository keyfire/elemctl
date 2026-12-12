"""Tests of the deploy verdict logic (ok/applied) on a stub client."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from elemctl.deploy import deploy_from_sources, verify_deploy
from elemctl.errors import ApiError, ElemctlError


class FakeDeployClient:
    """A stub client carrying the public methods that deploy uses."""

    def __init__(
        self,
        *,
        applied_version="1.0-5",
        applied_version_id=None,
        status="Running",
        uri="https://app.test/x",
        tasks=None,
        latest=None,
        uri_status=200,
        upload_response=None,
    ):
        self._applied_version = applied_version
        self._applied_version_id = applied_version_id
        self._status = status
        self._uri = uri
        self._tasks = tasks or []
        self._latest = latest
        self._uri_status = uri_status
        self._upload_response = upload_response or {"image-id": "asm-777"}
        self.apply_calls = []
        self.upload_kwargs = None
        self.latest_base = None

    def resolve_app_id(self, name_or_id):
        # deploy addresses an application by id or by name, like the other commands
        return name_or_id

    def latest_assembly(self, project_id, base_version=None):
        self.latest_base = base_version
        return self._latest

    def upload_assembly(self, data, **kwargs):
        assert data[:2] == b"PK"  # it has to be a real zip
        self.upload_kwargs = kwargs
        return self._upload_response

    def apply_build(self, app_id, **kwargs):
        self.apply_calls.append((app_id, kwargs))

    def ensure_running(self, app_id, log=None):
        return self._card()

    def get_app(self, app_id):
        return self._card()

    def list_app_tasks(self, app_id=""):
        return self._tasks

    def check_uri(self, uri):
        return self._uri_status

    def find_extension_build(self, assembly_id):
        # No extension project on this stand: a build the card does not name is a rollback.
        return None

    def _card(self):
        card = {"id": "app-1", "name": "demo-app", "status": self._status, "uri": self._uri}
        source = {}
        if self._applied_version is not None:
            source["project-version"] = self._applied_version
        if self._applied_version_id is not None:
            source["project-version-id"] = self._applied_version_id
        card["source"] = source
        return card


def _future_iso(minutes=5):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def test_deploy_success(project_factory, tmp_path):
    client = FakeDeployClient(
        latest={"assembly-version": "1.0-4", "id": "asm-4"}, applied_version="1.0-5"
    )
    log_lines = []

    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "dist",
        log=log_lines.append,
    )

    # The version is auto-incremented from the project's latest assembly.
    assert report.version == "1.0-5"
    assert report.assembly_id == "asm-777"
    assert report.applied is True
    assert report.applied_version == "1.0-5"
    assert report.ok is True
    assert report.problems == []
    assert report.uri_status == 200
    assert [(app, args["image_id"]) for app, args in client.apply_calls] == [("app-1", "asm-777")]
    assert log_lines  # progress was reported through the callback


def test_deploy_detects_silent_rollback(project_factory, tmp_path):
    # The platform rolled back: the applied version stayed the old one.
    client = FakeDeployClient(
        latest={"assembly-version": "1.0-4", "id": "asm-4"}, applied_version="1.0-4"
    )
    report = deploy_from_sources(
        client, "app-1", "proj-1", project_dir=project_factory(), output_dir=tmp_path / "d"
    )
    assert report.applied is False
    assert report.ok is False
    assert any("не совпадает" in problem for problem in report.problems)


def test_deploy_trusts_assembly_id_over_renumbered_version(project_factory, tmp_path):
    # The server numbers a build uploaded into a project itself (archive 1.0-1139 is listed
    # as 1.0-3) - matching by the version string reported a false rollback. What confirms the
    # apply is the id of the applied assembly matching the uploaded one.
    client = FakeDeployClient(
        latest={"assembly-version": "1.0-1138", "id": "asm-old"},
        applied_version="1.0-3",
        applied_version_id="asm-777",
    )
    report = deploy_from_sources(
        client, "app-1", "proj-1", project_dir=project_factory(), output_dir=tmp_path / "d"
    )
    assert report.applied is True
    assert report.ok is True
    assert report.applied_version_id == "asm-777"
    assert report.problems == []


def test_deploy_detects_rollback_by_assembly_id(project_factory, tmp_path):
    # A rollback with the id known: the previously applied assembly stayed in place.
    client = FakeDeployClient(
        latest={"assembly-version": "1.0-4", "id": "asm-4"},
        applied_version="1.0-5",
        applied_version_id="asm-old",
    )
    report = deploy_from_sources(
        client, "app-1", "proj-1", project_dir=project_factory(), output_dir=tmp_path / "d"
    )
    assert report.applied is False
    assert report.ok is False
    assert any("применённая сборка" in problem for problem in report.problems)


def test_deploy_fails_on_fresh_error_task(project_factory, tmp_path):
    client = FakeDeployClient(
        applied_version="1.0-1",
        tasks=[
            {
                "id": "t1",
                "status": "Failed",
                "operation-type": "ProjectUpdate",
                "error-message": "ошибка компиляции",
                "start-date": _future_iso(),
            }
        ],
    )
    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "d",
        version="1.0-1",
    )
    assert report.ok is False
    assert any("ошибка компиляции" in problem for problem in report.problems)


def _refused_task(message):
    return {
        "id": "t1",
        "status": "Failed",
        "operation-type": "UpdateApplication",
        "error-message": message,
        "start-date": _future_iso(),
    }


def test_a_refused_apply_without_compilation_errors_points_at_the_server_log(
    project_factory, tmp_path
):
    """The task says "Contact administrator for details" and names no file.

    The report had nothing more to offer, while the cause sat in the log of the server: the
    last "Caused by" line, with "SrcPath:" beside it naming the file the apply stopped at.
    """
    client = FakeDeployClient(
        applied_version="1.0-0",
        tasks=[_refused_task("Ошибка обновления приложения: Contact administrator for details")],
    )
    log_lines = []

    report = deploy_from_sources(
        client, "app-1", "proj-1", project_dir=project_factory(), output_dir=tmp_path / "d",
        version="1.0-1", log=log_lines.append,
    )

    assert report.ok is False
    assert "server.log" in report.hint
    assert "Caused by" in report.hint and "SrcPath" in report.hint
    assert report.to_dict()["hint"] == report.hint
    assert any("Caused by" in line for line in log_lines)


def test_a_compilation_error_in_the_task_needs_no_hint(project_factory, tmp_path):
    client = FakeDeployClient(
        applied_version="1.0-0",
        tasks=[_refused_task(
            'acme/crm/Основное/Проверка.xbsl [4:22]: <Сервер> Variable "Х" is not defined'
        )],
    )

    report = deploy_from_sources(
        client, "app-1", "proj-1", project_dir=project_factory(), output_dir=tmp_path / "d",
        version="1.0-1",
    )

    assert report.ok is False
    assert report.hint == ""
    assert report.to_dict()["hint"] is None


def test_an_error_status_without_compilation_errors_carries_the_hint(project_factory, tmp_path):
    """An apply that leaves the application in Error ends with an error, not with a report.

    The error then carries the same hint, and the text has it too: the MCP tool shows the
    text of the error alone.
    """

    class ErrorAfterApply(FakeDeployClient):
        def ensure_running(self, app_id, log=None):
            raise ApiError(
                "приложение app-1 в статусе Error: Неизвестная ошибка\n"
                "UpdateApplication: Ошибка обновления приложения: Contact administrator for details",
                body={"id": "app-1", "status": "Error"},
            )

    with pytest.raises(ApiError) as excinfo:
        deploy_from_sources(
            ErrorAfterApply(), "app-1", "proj-1", project_dir=project_factory(),
            output_dir=tmp_path / "d", version="1.0-1",
        )

    assert "server.log" in (excinfo.value.hint or "")
    assert "server.log" in str(excinfo.value)
    assert excinfo.value.to_dict()["hint"] == excinfo.value.hint


def test_deploy_ignores_old_error_tasks(project_factory, tmp_path):
    # An old error out of the history (from before the deploy started) must not spoil the verdict.
    client = FakeDeployClient(
        applied_version="1.0-1",
        tasks=[
            {
                "id": "t0",
                "status": "Error",
                "start-date": "2020-01-01T00:00:00Z",
                "error-message": "древняя ошибка",
            }
        ],
    )
    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "d",
        version="1.0-1",
    )
    assert report.ok is True
    assert report.problems == []


def test_deploy_applied_none_when_version_unknown(project_factory, tmp_path):
    # A card with no source.project-version: the apply is neither confirmed nor refuted.
    client = FakeDeployClient(applied_version=None)
    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "d",
        version="1.0-1",
    )
    assert report.applied is None
    assert report.ok is True


def test_uri_status_401_is_not_a_problem(project_factory, tmp_path):
    # A closed application answers 401 - that is information, not a problem.
    client = FakeDeployClient(applied_version="1.0-1", uri_status=401)
    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "d",
        version="1.0-1",
    )
    assert report.uri_status == 401
    assert report.ok is True


def test_report_to_dict_kebab_case(project_factory, tmp_path):
    client = FakeDeployClient(applied_version="1.0-1")
    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "d",
        version="1.0-1",
    )
    payload = report.to_dict()
    assert set(payload) == {
        "app-id",
        "app-name",
        "app-id-source",
        "project-id",
        "project-id-source",
        "uri",
        "status",
        "version",
        "assembly-id",
        "assembly-version",
        "renumbered",
        "applied-version",
        "applied-version-id",
        "applied",
        "uri-status",
        "problems",
        "problems-lines",
        "ok",
        "dirty",
        "dirty-files",
        "schema-check",
        "schema-warnings",
        "schema-commit",
        "schema-commit-source",
        "hint",
        "extension-project-id",
        "extension",
        "target",
        "report-file",
        "rollback",
    }
    assert payload["ok"] is True


def test_verify_deploy_standalone():
    client = FakeDeployClient(applied_version="1.0-7")
    since = datetime.now(timezone.utc) - timedelta(minutes=30)

    good = verify_deploy(client, "app-1", expected_version="1.0-7", since=since)
    assert good.applied is True
    assert good.ok is True

    bad = verify_deploy(client, "app-1", expected_version="1.0-8", since=since)
    assert bad.applied is False
    assert bad.ok is False


def test_verify_deploy_standalone_by_assembly_id():
    # The id outweighs the version string: a renumbered version that does not match is harmless.
    client = FakeDeployClient(applied_version="1.0-3", applied_version_id="asm-9")
    since = datetime.now(timezone.utc) - timedelta(minutes=30)

    good = verify_deploy(
        client, "app-1", expected_version="1.0-1139", expected_assembly_id="asm-9", since=since
    )
    assert good.applied is True
    assert good.ok is True

    bad = verify_deploy(client, "app-1", expected_assembly_id="asm-10", since=since)
    assert bad.applied is False
    assert bad.ok is False


def test_deploy_reports_dirty_tree(project_factory, tmp_path, monkeypatch):
    """Uncommitted changes of the project directory show up in the log and in the report.

    The build captures the disk as of the moment it starts: with edits going on in
    parallel a half-baked state lands in the archive, and that must not be kept quiet.
    """
    from elemctl import deploy as deploy_module

    original = deploy_module.build_assembly

    def dirty_build(*args, **kwargs):
        result = original(*args, **kwargs)
        result.dirty_files = ["acme/crm/Проект.xbsl", "acme/crm/Новый.yaml"]
        return result

    monkeypatch.setattr(deploy_module, "build_assembly", dirty_build)
    client = FakeDeployClient(applied_version="1.0-1")
    log_lines = []

    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "dist",
        version="1.0-1",
        log=log_lines.append,
    )

    assert report.dirty_files == ["acme/crm/Проект.xbsl", "acme/crm/Новый.yaml"]
    payload = report.to_dict()
    assert payload["dirty"] is True
    assert payload["dirty-files"] == ["acme/crm/Проект.xbsl", "acme/crm/Новый.yaml"]
    warning = [line for line in log_lines if "незакоммиченные" in line]
    assert warning and "Проект.xbsl" in warning[0]
    # Tree cleanliness is a warning, not a problem with the apply.
    assert report.problems == [] and report.ok is True


def test_deploy_outside_repository_dirty_unknown(project_factory, tmp_path):
    """Outside a git repository cleanliness is unknown: dirty is null and no warning is issued."""
    client = FakeDeployClient(applied_version="1.0-1")
    log_lines = []
    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "dist",
        version="1.0-1",
        log=log_lines.append,
    )
    assert report.dirty_files is None
    assert report.to_dict()["dirty"] is None
    assert not [line for line in log_lines if "незакоммиченные" in line]


def test_report_names_the_target_and_where_it_came_from(project_factory, tmp_path):
    """The report names the application, its name and the origin of each id.

    A deploy to the wrong application is the mistake this closes: an id taken from
    the environment must not look the same as one given explicitly.
    """
    client = FakeDeployClient(applied_version="1.0-1")
    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "dist",
        version="1.0-1",
        app_id_source="env",
        project_id_source="flag",
    )
    payload = report.to_dict()
    assert payload["app-id"] == "app-1" and payload["app-name"] == "demo-app"
    assert payload["app-id-source"] == "env"
    assert payload["project-id"] == "proj-1" and payload["project-id-source"] == "flag"


def test_target_is_announced_before_the_build(project_factory, tmp_path):
    """The target line comes FIRST - while there is still time to interrupt."""
    client = FakeDeployClient(applied_version="1.0-1")
    log_lines = []
    deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "dist",
        version="1.0-1",
        app_id_source="env",
        project_id_source="env",
        log=log_lines.append,
    )
    assert "app-1" in log_lines[0] and "proj-1" in log_lines[0]
    assert "окружения" in log_lines[0]


class SchemaGuardClient(FakeDeployClient):
    """A client whose applied build points at a known commit.

    Before the apply the card names the previously applied assembly (that is what
    the guard reads); after it, the one just uploaded - otherwise the verdict would
    see a rollback that never happened.
    """

    def __init__(self, *, commit_id="c0ffee", **kwargs):
        super().__init__(applied_version="1.0-1", applied_version_id="asm-applied", **kwargs)
        self._commit_id = commit_id

    def list_assemblies(self, project_id):
        return [{"id": "asm-applied", "commit-id": self._commit_id}]

    def apply_build(self, app_id, **kwargs):
        super().apply_build(app_id, **kwargs)
        self._applied_version_id = kwargs.get("image_id") or self._applied_version_id


def test_a_narrowing_refuses_the_deploy_before_anything_is_built(project_factory, tmp_path, monkeypatch):
    """The refusal comes before the build - nothing is built and nothing uploaded."""
    from elemctl import deploy as deploy_module

    project_dir = project_factory()
    (project_dir / "Справочник.yaml").write_text(
        "Реквизиты:\n    -\n        Ид: a1\n        Имя: Код\n        Тип: Строка\n"
        "        МаксимальнаяДлина: 50\n",
        encoding="utf-8",
    )
    before = (
        "Реквизиты:\n    -\n        Ид: a1\n        Имя: Код\n        Тип: Строка\n"
        "        МаксимальнаяДлина: 200\n"
    )
    monkeypatch.setattr(
        deploy_module, "_git_show",
        lambda project_dir, commit, relative: before if relative == "Справочник.yaml" else "",
    )
    client = SchemaGuardClient()

    with pytest.raises(ElemctlError) as error:
        deploy_from_sources(
            client, "app-1", "proj-1", project_dir=project_dir, output_dir=tmp_path / "d",
        )

    assert "Код" in str(error.value) and "--allow-data-loss" in str(error.value)
    assert client.upload_kwargs is None  # nothing was uploaded
    assert client.apply_calls == []


def test_allow_data_loss_lets_the_narrowing_through(project_factory, tmp_path, monkeypatch):
    from elemctl import deploy as deploy_module

    project_dir = project_factory()
    (project_dir / "Справочник.yaml").write_text(
        "Реквизиты:\n    -\n        Ид: a1\n        Имя: Код\n        Тип: Строка\n"
        "        МаксимальнаяДлина: 50\n",
        encoding="utf-8",
    )
    before = (
        "Реквизиты:\n    -\n        Ид: a1\n        Имя: Код\n        Тип: Строка\n"
        "        МаксимальнаяДлина: 200\n"
    )
    monkeypatch.setattr(
        deploy_module, "_git_show",
        lambda project_dir, commit, relative: before if relative == "Справочник.yaml" else "",
    )
    log_lines = []

    report = deploy_from_sources(
        SchemaGuardClient(), "app-1", "proj-1", project_dir=project_dir,
        output_dir=tmp_path / "d", version="1.0-1", allow_data_loss=True, log=log_lines.append,
    )

    assert report.ok is True
    assert any("пересозданы" in line for line in log_lines)
    assert report.schema_check == "allowed"


def test_the_guard_reads_an_english_project_at_the_commit(tmp_path, monkeypatch):
    """A Project.yaml at the applied commit is proof enough that the commit is readable.

    The availability probe used to ask git for Проект.yaml only, so on an English
    project the guard always answered "commit-unavailable" and silently stepped
    aside - a narrowing there was never judged.
    """
    from elemctl import deploy as deploy_module

    project_dir = tmp_path / "repo-en" / "acme" / "crm"
    project_dir.mkdir(parents=True)
    (project_dir / "Project.yaml").write_text(
        "Name: crm\nVendor: acme\nVersion: 1.0\n", encoding="utf-8"
    )
    (project_dir / "Catalog.yaml").write_text(
        "Attributes:\n    -\n        Id: a1\n        Name: Code\n        Type: String\n"
        "        MaxLength: 50\n",
        encoding="utf-8",
    )
    earlier = {
        "Project.yaml": "Name: crm\nVendor: acme\nVersion: 1.0\n",
        "Catalog.yaml": (
            "Attributes:\n    -\n        Id: a1\n        Name: Code\n        Type: String\n"
            "        MaxLength: 200\n"
        ),
    }
    monkeypatch.setattr(
        deploy_module, "_git_show",
        lambda project_dir, commit, relative: earlier.get(relative),
    )

    with pytest.raises(ElemctlError) as error:
        deploy_from_sources(
            SchemaGuardClient(), "app-1", "proj-1",
            project_dir=project_dir, output_dir=tmp_path / "d",
        )
    assert "Code" in str(error.value) and "--allow-data-loss" in str(error.value)


def test_without_a_commit_id_the_guard_steps_aside(project_factory, tmp_path):
    """Being unable to compare is not evidence of danger - the deploy goes on, saying so.

    The message names the build without a commit and where a commit comes from, and the
    report records the skip - a skipped check must not read as a passed one. The last
    lines say it once more: they are the ones read, and a passed verification alone read
    as if the schema had been checked too.
    """
    log_lines = []
    report = deploy_from_sources(
        SchemaGuardClient(commit_id=""), "app-1", "proj-1",
        project_dir=project_factory(), output_dir=tmp_path / "d", version="1.0-1",
        log=log_lines.append,
    )
    assert report.ok is True
    skip = next(line for line in log_lines if "сверка схемы не выполнена" in line)
    assert "asm-applied" in skip and "не записан коммит" in skip
    assert report.schema_check == "skipped:no-commit-id"
    assert report.to_dict()["schema-check"] == "skipped:no-commit-id"
    assert "не проводилась (no-commit-id)" in log_lines[-1]


def _guard_catalog(project_dir, text):
    (project_dir / "Задачи.yaml").write_text(text, encoding="utf-8")


CATALOG_BEFORE = (
    "ВидЭлемента: Справочник\nИмя: Задачи\n"
    "ТабличныеЧасти:\n"
    "    -\n        Ид: t1\n        Имя: Шаги\n        Реквизиты:\n"
    "            -\n                Ид: a1\n                Имя: Шаг\n"
    "                Тип: Строка\n                МаксимальнаяДлина: 100\n"
    "    -\n        Ид: t2\n        Имя: Исполнители\n        Реквизиты:\n"
    "            -\n                Ид: a2\n                Имя: Исполнитель\n"
    "                Тип: Строка\n"
)


def _earlier(monkeypatch, files):
    """The applied commit as the guard reads it: these files and nothing else."""
    from elemctl import deploy as deploy_module

    monkeypatch.setattr(
        deploy_module, "_git_show",
        lambda project_dir, commit, relative: files.get(relative, ""),
    )
    monkeypatch.setattr(deploy_module, "_git_files", lambda project_dir, commit: list(files))


def test_a_removed_tabular_part_is_named_and_the_deploy_goes_on(
    project_factory, tmp_path, monkeypatch
):
    """A removal is a deliberate edit, like a removed attribute: named, never refused.

    The server applies it without a question and takes the rows along, which is why the
    line is said before the build, while the deploy can still be interrupted.
    """
    project_dir = project_factory()
    _guard_catalog(project_dir, CATALOG_BEFORE[: CATALOG_BEFORE.index("    -\n        Ид: t2")])
    _earlier(monkeypatch, {"Задачи.yaml": CATALOG_BEFORE})
    log_lines = []

    report = deploy_from_sources(
        SchemaGuardClient(), "app-1", "proj-1", project_dir=project_dir,
        output_dir=tmp_path / "d", version="1.0-1", log=log_lines.append,
    )

    assert report.ok is True
    assert report.schema_check == "warned"
    assert report.to_dict()["schema-warnings"] == [
        "Задачи.yaml: снимается табличная часть Исполнители объекта Задачи – строки будут удалены"
    ]
    removal = [line for line in log_lines if "снимается табличная часть" in line]
    built = [index for index, line in enumerate(log_lines) if "собран архив" in line]
    assert removal and log_lines.index(removal[0]) < built[0]  # said before the build
    assert "сняло элементы с данными: 1" in log_lines[-1]


def test_a_narrowed_attribute_of_a_tabular_part_refuses_the_deploy(
    project_factory, tmp_path, monkeypatch
):
    project_dir = project_factory()
    _guard_catalog(project_dir, CATALOG_BEFORE.replace("МаксимальнаяДлина: 100", "МаксимальнаяДлина: 20"))
    _earlier(monkeypatch, {"Задачи.yaml": CATALOG_BEFORE})
    client = SchemaGuardClient()

    with pytest.raises(ElemctlError) as error:
        deploy_from_sources(
            client, "app-1", "proj-1", project_dir=project_dir, output_dir=tmp_path / "d",
        )

    assert "Шаги.Шаг" in str(error.value) and "--allow-data-loss" in str(error.value)
    assert client.upload_kwargs is None


def test_the_guard_finds_the_project_directory_the_way_the_build_does(
    project_factory, tmp_path, monkeypatch
):
    """Without --project-dir the guard used to skip as "no-project-dir" and then the build
    found that very directory by itself."""
    project_dir = project_factory()
    _guard_catalog(project_dir, CATALOG_BEFORE)
    _earlier(monkeypatch, {"Задачи.yaml": CATALOG_BEFORE})
    monkeypatch.chdir(project_dir)

    report = deploy_from_sources(
        SchemaGuardClient(), "app-1", "proj-1", output_dir=tmp_path / "d", version="1.0-1",
    )

    assert report.schema_check == "clean"


class _UnreadableListClient(SchemaGuardClient):
    def list_assemblies(self, project_id):
        raise ApiError("Console API ответил 500", status=500)


def test_a_list_that_could_not_be_read_is_not_a_build_without_a_commit(project_factory, tmp_path):
    """Every failure of the guard used to be reported as a missing commit - with the cause
    of a missing commit explained beside it."""
    log_lines = []
    report = deploy_from_sources(
        _UnreadableListClient(), "app-1", "proj-1", project_dir=project_factory(),
        output_dir=tmp_path / "d", version="1.0-1", log=log_lines.append,
    )
    assert report.schema_check == "skipped:read-failed"
    skip = next(line for line in log_lines if "сверка схемы не выполнена" in line)
    assert "не удалось прочитать" in skip and "500" in skip
    assert not any("не записан коммит" in line for line in log_lines)


class _ForeignBuildClient(SchemaGuardClient):
    def list_assemblies(self, project_id):
        return [{"id": "asm-other", "commit-id": "c0ffee"}]


def test_a_build_the_project_does_not_list_is_named_as_such(project_factory, tmp_path):
    log_lines = []
    report = deploy_from_sources(
        _ForeignBuildClient(), "app-1", "proj-1", project_dir=project_factory(),
        output_dir=tmp_path / "d", version="1.0-1", log=log_lines.append,
    )
    assert report.schema_check == "skipped:applied-build-not-listed"
    assert any("asm-applied" in line and "proj-1" in line for line in log_lines)


def test_a_card_without_an_applied_build_is_named_as_such(project_factory, tmp_path):
    report = deploy_from_sources(
        FakeDeployClient(applied_version="1.0-1"), "app-1", "proj-1",
        project_dir=project_factory(), output_dir=tmp_path / "d", version="1.0-1",
    )
    assert report.schema_check == "skipped:no-applied-build"


class _ImageIdClient(SchemaGuardClient):
    def list_assemblies(self, project_id):
        return [{"image-id": "asm-applied", "commit-id": "c0ffee"}]


def test_the_applied_build_is_found_under_any_id_field(project_factory, tmp_path, monkeypatch):
    """A listing may carry the id in image-id: the guard used to look at id alone."""
    project_dir = project_factory()
    _guard_catalog(project_dir, CATALOG_BEFORE)
    _earlier(monkeypatch, {"Задачи.yaml": CATALOG_BEFORE})

    report = deploy_from_sources(
        _ImageIdClient(), "app-1", "proj-1", project_dir=project_dir,
        output_dir=tmp_path / "d", version="1.0-1",
    )

    assert report.schema_check == "clean"


# --- the commit of the applied build from the local registry -------------------


def _remember_applied(**fields):
    """The registry line of the applied build of SchemaGuardClient, as an upload wrote it."""
    from elemctl.registry import remember_upload

    values = {
        "assembly_id": "asm-applied",
        "project_id": "proj-1",
        "version": "1.0-1",
        "branch": "main",
        "commit": "c0ffee",
        "dirty": False,
        "project_dir": None,
        "file": None,
        "stand": "",
        "command": "probe",
    }
    values.update(fields)
    assert remember_upload(**values) == ""


def test_the_registry_gives_the_guard_the_commit_the_card_lacks(
    project_factory, tmp_path, monkeypatch
):
    """A build that created its project carries no commit on its card, and the guard used to
    step aside as "no-commit-id" while the registry of this machine knew the commit."""
    project_dir = project_factory()
    _guard_catalog(project_dir, CATALOG_BEFORE.replace("МаксимальнаяДлина: 100", "МаксимальнаяДлина: 20"))
    _earlier(monkeypatch, {"Задачи.yaml": CATALOG_BEFORE})
    _remember_applied()
    client = SchemaGuardClient(commit_id="")
    log_lines = []

    with pytest.raises(ElemctlError) as error:
        deploy_from_sources(
            client, "app-1", "proj-1", project_dir=project_dir, output_dir=tmp_path / "d",
            log=log_lines.append,
        )

    assert "Шаги.Шаг" in str(error.value)
    assert client.upload_kwargs is None
    said = next(line for line in log_lines if "из локального реестра загрузок" in line)
    assert "c0ffee" in said and "asm-applied" in said


def test_the_report_names_the_commit_it_compared_with_and_its_source(
    project_factory, tmp_path, monkeypatch
):
    project_dir = project_factory()
    _guard_catalog(project_dir, CATALOG_BEFORE)
    _earlier(monkeypatch, {"Задачи.yaml": CATALOG_BEFORE})
    _remember_applied(commit="beef42")

    from_registry = deploy_from_sources(
        SchemaGuardClient(commit_id=""), "app-1", "proj-1", project_dir=project_dir,
        output_dir=tmp_path / "d", version="1.0-1",
    ).to_dict()
    from_card = deploy_from_sources(
        SchemaGuardClient(), "app-1", "proj-1", project_dir=project_dir,
        output_dir=tmp_path / "e", version="1.0-1",
    ).to_dict()

    assert from_registry["schema-check"] == "clean"
    assert (from_registry["schema-commit"], from_registry["schema-commit-source"]) == (
        "beef42", "registry",
    )
    # The card wins when it has a commit: the registry is this machine's memory, the card is
    # the platform's record.
    assert (from_card["schema-commit"], from_card["schema-commit-source"]) == (
        "c0ffee", "platform",
    )


def test_a_skipped_check_names_no_commit(project_factory, tmp_path):
    report = deploy_from_sources(
        SchemaGuardClient(commit_id=""), "app-1", "proj-1", project_dir=project_factory(),
        output_dir=tmp_path / "d", version="1.0-1",
    ).to_dict()

    assert report["schema-check"] == "skipped:no-commit-id"
    assert report["schema-commit"] is None and report["schema-commit-source"] is None


def test_a_registry_commit_of_a_dirty_tree_is_said_to_miss_the_changes(
    project_factory, tmp_path, monkeypatch
):
    """The build was made from uncommitted changes, which its commit does not carry."""
    project_dir = project_factory()
    _guard_catalog(project_dir, CATALOG_BEFORE)
    _earlier(monkeypatch, {"Задачи.yaml": CATALOG_BEFORE})
    _remember_applied(dirty=True)
    log_lines = []

    deploy_from_sources(
        SchemaGuardClient(commit_id=""), "app-1", "proj-1", project_dir=project_dir,
        output_dir=tmp_path / "d", version="1.0-1", log=log_lines.append,
    )

    said = next(line for line in log_lines if "из локального реестра загрузок" in line)
    assert "незакоммиченными правками" in said


def test_a_registry_line_without_a_commit_leaves_the_check_skipped(project_factory, tmp_path):
    """A build uploaded as a file outside a repository is remembered without a commit."""
    _remember_applied(commit="", dirty=None)
    log_lines = []

    report = deploy_from_sources(
        SchemaGuardClient(commit_id=""), "app-1", "proj-1", project_dir=project_factory(),
        output_dir=tmp_path / "d", version="1.0-1", log=log_lines.append,
    )

    assert report.schema_check == "skipped:no-commit-id"
    skip = next(line for line in log_lines if "сверка схемы не выполнена" in line)
    assert "реестр загрузок его не знает" in skip


# --- an element with data of its own removed whole -----------------------------

# The catalog as the platform writes it: an element carries its Ид, and the guard follows
# an element by it.
CATALOG_WITH_ID = CATALOG_BEFORE.replace(
    "Имя: Задачи\n", "Ид: 3c5d7e9f-2a4b-4c6d-8e0f-1a3b5c7d9e2f\nИмя: Задачи\n", 1
)


def test_a_catalog_removed_whole_refuses_the_deploy_before_the_build(
    project_factory, tmp_path, monkeypatch
):
    """The guard read the files on disk, so a catalog whose file is gone went unnoticed and
    its table went with every row. It weighs as much as a narrowing now."""
    project_dir = project_factory()
    _earlier(monkeypatch, {"Задачи.yaml": CATALOG_WITH_ID})
    client = SchemaGuardClient()

    with pytest.raises(ElemctlError) as error:
        deploy_from_sources(
            client, "app-1", "proj-1", project_dir=project_dir, output_dir=tmp_path / "d",
        )

    assert "снимается справочник Задачи целиком" in str(error.value)
    assert "--allow-data-loss" in str(error.value)
    assert client.upload_kwargs is None


def test_allow_data_loss_lets_a_removed_catalog_through(project_factory, tmp_path, monkeypatch):
    project_dir = project_factory()
    _earlier(monkeypatch, {"Задачи.yaml": CATALOG_WITH_ID})
    log_lines = []

    report = deploy_from_sources(
        SchemaGuardClient(), "app-1", "proj-1", project_dir=project_dir,
        output_dir=tmp_path / "d", version="1.0-1", allow_data_loss=True,
        log=log_lines.append,
    )

    assert report.ok is True and report.schema_check == "allowed"
    allowed = next(line for line in log_lines if "--allow-data-loss" in line)
    assert "снимается справочник Задачи целиком" in allowed


def _commit_all(root, message):
    import subprocess

    def run(*args):
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, check=True,
            encoding="utf-8", errors="replace",
        ).stdout.strip()

    if not (root / ".git").exists():
        run("init", "-q")
        run("config", "user.email", "guard@example.test")
        run("config", "user.name", "Guard")
    run("add", "-A")
    run("commit", "-q", "-m", message)
    return run("rev-parse", "HEAD")


def test_the_files_of_the_applied_commit_come_from_git(project_factory, tmp_path):
    """The whole path on a real repository: the list of the commit, the Cyrillic names in it
    and the text of the file that is gone from the disk."""
    import shutil

    if shutil.which("git") is None:
        pytest.skip("git недоступен")
    project_dir = project_factory()
    (project_dir / "Основное").mkdir()
    (project_dir / "Основное" / "Задачи.yaml").write_text(CATALOG_WITH_ID, encoding="utf-8")
    commit = _commit_all(project_dir.parents[1], "catalog")
    (project_dir / "Основное" / "Задачи.yaml").unlink()

    with pytest.raises(ElemctlError) as error:
        deploy_from_sources(
            SchemaGuardClient(commit_id=commit), "app-1", "proj-1", project_dir=project_dir,
            output_dir=tmp_path / "d",
        )

    assert "Основное/Задачи.yaml: снимается справочник Задачи целиком" in str(error.value)


def test_a_catalog_described_anew_in_its_file_refuses_the_deploy(project_factory, tmp_path):
    """Checked live: a catalog described anew under its old path and name - a new Ид for the
    element and for its fields - was applied without a question and came out empty. The
    guard used to name only the fields as removed and let the deploy through."""
    import shutil

    if shutil.which("git") is None:
        pytest.skip("git недоступен")
    project_dir = project_factory()
    (project_dir / "Основное").mkdir()
    catalog = project_dir / "Основное" / "Задачи.yaml"
    catalog.write_text(CATALOG_WITH_ID, encoding="utf-8")
    commit = _commit_all(project_dir.parents[1], "catalog")
    catalog.write_text(
        CATALOG_WITH_ID.replace(
            "3c5d7e9f-2a4b-4c6d-8e0f-1a3b5c7d9e2f", "4d6e8f0a-3b5c-4d7e-9f1a-2b4c6d8e0f3a"
        ),
        encoding="utf-8",
    )
    client = SchemaGuardClient(commit_id=commit)

    with pytest.raises(ElemctlError) as error:
        deploy_from_sources(
            client, "app-1", "proj-1", project_dir=project_dir, output_dir=tmp_path / "d",
        )

    assert "Основное/Задачи.yaml: новый Ид у элемента Задачи (справочник)" in str(error.value)
    assert "3c5d7e9f-2a4b-4c6d-8e0f-1a3b5c7d9e2f" in str(error.value)
    assert client.upload_kwargs is None


# --- the server numbers a build uploaded into a project itself ------------------
#
# Seen live: the archive of `1.0.0-i1` became `1.0.0-1`,
# `1.0.0-10001` became `1.0.0-2`, a number already taken moved on to the next one, and
# `1.0.1-7` became `1.0.0-502` - the base is the Версия of the descriptor, not the archive's.
# The answer of the upload is the card of the build, with the number the server handed out.


def _card_of_upload(version):
    return {"id": "asm-777", "assembly-version": version, "project-version": version}


def test_a_renumbered_build_is_named_and_reported(project_factory, tmp_path):
    """The report answered ok: true, and only version against applied-version told of it."""
    client = FakeDeployClient(
        applied_version="1.0-6", applied_version_id="asm-777",
        upload_response=_card_of_upload("1.0-6"),
    )
    log_lines = []

    report = deploy_from_sources(
        client, "app-1", "proj-1", project_dir=project_factory(), output_dir=tmp_path / "d",
        version="1.0-i1", log=log_lines.append,
    )
    payload = report.to_dict()

    assert report.ok is True
    assert (payload["version"], payload["assembly-version"], payload["renumbered"]) == (
        "1.0-i1", "1.0-6", True,
    )
    said = next(line for line in log_lines if "записал сборку как 1.0-6" in line)
    assert "1.0-i1" in said and "плюс один" in said
    uploaded = next(index for index, line in enumerate(log_lines) if "сборка загружена" in line)
    assert log_lines.index(said) == uploaded + 1  # said right after the upload


def test_a_version_the_server_cannot_keep_is_named_before_the_build(project_factory, tmp_path):
    """A suffix that is not a number, a version without one and another base never survive."""
    for version in ("1.0-i1", "1.0", "2.0-7"):
        log_lines = []
        deploy_from_sources(
            FakeDeployClient(applied_version="1.0-1", upload_response=_card_of_upload("1.0-1")),
            "app-1", "proj-1", project_dir=project_factory(repo_name=f"repo-{version}"),
            output_dir=tmp_path / version, version=version, log=log_lines.append,
        )
        said = [line for line in log_lines if "сервер не сохранит" in line]
        built = next(index for index, line in enumerate(log_lines) if "собран архив" in line)
        assert said and log_lines.index(said[0]) < built, version
        assert "(1.0)" in said[0]  # the base the server takes: the Версия of the descriptor


def test_a_number_of_the_project_base_is_not_warned_about(project_factory, tmp_path):
    log_lines = []
    report = deploy_from_sources(
        FakeDeployClient(applied_version="1.0-5", upload_response=_card_of_upload("1.0-5")),
        "app-1", "proj-1", project_dir=project_factory(), output_dir=tmp_path / "d",
        version="1.0-5", log=log_lines.append,
    )

    assert not [line for line in log_lines if "не сохранит" in line or "записал" in line]
    assert report.renumbered is False and report.assembly_version == "1.0-5"


def test_an_upload_answering_without_a_version_leaves_the_question_open(
    project_factory, tmp_path
):
    report = deploy_from_sources(
        FakeDeployClient(applied_version="1.0-5"), "app-1", "proj-1",
        project_dir=project_factory(), output_dir=tmp_path / "d", version="1.0-5",
    )

    assert report.renumbered is None and report.to_dict()["assembly-version"] is None


def test_the_version_fallback_compares_with_the_server_version(project_factory, tmp_path):
    """Without an id to compare, the archive's version is on no card: the server's one is."""
    client = FakeDeployClient(applied_version="1.0-6", upload_response={"assembly-version": "1.0-6"})

    report = deploy_from_sources(
        client, "app-1", "proj-1", project_dir=project_factory(), output_dir=tmp_path / "d",
        version="1.0-i1",
    )

    assert report.applied is True and report.ok is True
    # Applied by project and version, as the server knows the build.
    assert client.apply_calls[0][1]["assembly_version"] == "1.0-6"


# --- a deleted build keeps its number ---------------------------------------------
#
# Seen live: with `1.0.0-4` deleted from the top of the list, the next upload into the project
# became `1.0.0-5`, and with `1.0.0-50` and `1.0.0-51` deleted it became `1.0.0-52` while the
# list ended at `1.0.0-8`. The server counts on from the highest number it has ever given in
# the base, and the list shows only what is left, so a count from the list alone fell short
# and the deploy warned about a renumbering it had caused itself.


def _remember(version, project_id="proj-1"):
    from elemctl.registry import remember_upload

    return remember_upload(
        assembly_id=f"asm-{version}", project_id=project_id, version=version, branch="",
        commit="", dirty=None, project_dir=None, file=None, stand="https://stand.test",
        command="deploy",
    )


def test_the_count_goes_on_from_a_deleted_build_the_registry_remembers(project_factory, tmp_path):
    _remember("1.0-6")  # uploaded from this machine, deleted since: the list ends at 1.0-4
    client = FakeDeployClient(
        latest={"assembly-version": "1.0-4", "id": "asm-4"},
        applied_version="1.0-7", applied_version_id="asm-777",
        upload_response=_card_of_upload("1.0-7"),
    )
    log_lines = []

    report = deploy_from_sources(
        client, "app-1", "proj-1", project_dir=project_factory(), output_dir=tmp_path / "d",
        log=log_lines.append,
    )

    assert (report.version, report.assembly_version, report.renumbered) == (
        "1.0-7", "1.0-7", False,
    )
    assert not [line for line in log_lines if "записал сборку" in line]
    said = next(line for line in log_lines if "локального реестра загрузок" in line)
    built = next(index for index, line in enumerate(log_lines) if "собран архив" in line)
    assert "1.0-6" in said and log_lines.index(said) < built  # said before the build


def test_the_registry_of_another_project_another_base_or_a_probe_leaves_the_count_alone(
    project_factory, tmp_path
):
    _remember("1.0-9", project_id="proj-2")
    _remember("2.0-8")
    _remember("1.0-probe-ab12cd34")
    _remember("1.0-3")  # below what the list shows: the list answers
    log_lines = []

    report = deploy_from_sources(
        FakeDeployClient(
            latest={"assembly-version": "1.0-4", "id": "asm-4"}, applied_version="1.0-5",
            upload_response=_card_of_upload("1.0-5"),
        ),
        "app-1", "proj-1", project_dir=project_factory(), output_dir=tmp_path / "d",
        log=log_lines.append,
    )

    assert report.version == "1.0-5" and report.renumbered is False
    assert not [line for line in log_lines if "локального реестра загрузок" in line]


def test_a_counted_version_the_server_renumbers_is_explained_rather_than_warned(
    project_factory, tmp_path
):
    """A build uploaded from elsewhere and deleted since is out of sight of the count."""
    client = FakeDeployClient(
        latest={"assembly-version": "1.0-4", "id": "asm-4"},
        applied_version="1.0-9", applied_version_id="asm-777",
        upload_response=_card_of_upload("1.0-9"),
    )
    log_lines = []

    report = deploy_from_sources(
        client, "app-1", "proj-1", project_dir=project_factory(), output_dir=tmp_path / "d",
        log=log_lines.append,
    )

    assert report.ok is True and report.renumbered is True
    said = next(line for line in log_lines if "записал сборку как 1.0-9, а не 1.0-5" in line)
    assert not said.startswith("внимание")  # the guess was elemctl's, not the caller's
    assert "когда-либо выдавал" in said and "неоткуда" in said


def test_the_rule_of_the_warning_counts_the_numbers_ever_given(project_factory, tmp_path):
    """An explicit version keeps the warning, and the rule it quotes is the server's."""
    log_lines = []
    deploy_from_sources(
        FakeDeployClient(
            applied_version="1.0-6", applied_version_id="asm-777",
            upload_response=_card_of_upload("1.0-6"),
        ),
        "app-1", "proj-1", project_dir=project_factory(), output_dir=tmp_path / "d",
        version="1.0-2", log=log_lines.append,
    )

    said = next(line for line in log_lines if "записал сборку как 1.0-6" in line)
    assert said.startswith("внимание") and "когда-либо выдавал в этой базе" in said


# --- a refusal several lines long ---------------------------------------------


def test_problem_lines_break_a_multiline_refusal_into_plain_lines():
    """A JSON report escapes newlines and tabs; lines survive the trip as they are."""
    from elemctl.deploy import problem_lines

    refusal = "Ошибка применения:\n\tОбъект СостоянияЗаказов:\n\t\tзаписи стали неуникальными\n"

    assert problem_lines([refusal]) == [
        "Ошибка применения:",
        "    Объект СостоянияЗаказов:",
        "        записи стали неуникальными",
    ]


def test_the_report_carries_the_refusal_as_lines(project_factory, tmp_path):
    client = FakeDeployClient(applied_version="1.0-9")
    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "d",
        version="1.0-1",
    )
    payload = report.to_dict()

    assert report.ok is False  # the applied version does not match the uploaded one
    assert payload["problems-lines"]
    # No escape sequence is left anywhere in the lines - that is the whole point.
    assert all("\n" not in line and "\t" not in line for line in payload["problems-lines"])


def test_a_multiline_problem_is_logged_as_an_indented_block(project_factory, tmp_path):
    """The first line is marked as a problem, the rest are indented under it."""
    from elemctl.deploy import DeployReport, _log_outcome

    report = DeployReport(problems=["Отказ:\n\tвторая строка"], ok=False)
    lines = []
    _log_outcome(report, lines.append)

    assert "Отказ:" in lines[0]
    assert lines[1] == "        вторая строка"


def test_deploy_counts_the_version_within_the_project_base(project_factory, tmp_path):
    """The auto-increment asks for the latest build of the project's OWN base version, so a
    stray high counter of an old base does not leak into a freshly bumped project."""
    client = FakeDeployClient(latest=None, applied_version="1.0-1")
    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "dist",
        log=lambda _line: None,
    )
    assert client.latest_base == "1.0"
    assert report.version == "1.0-1"



@pytest.mark.parametrize("expected", [
    {"expected_app_name": "other-app"},
    {"expected_app_uri": "https://app.test/other"},
    {"expected_app_name": "demo-app", "expected_app_uri": "https://app.test/other"},
    {"expected_app_name": " "},
])
def test_deploy_refuses_an_unexpected_target_before_building(tmp_path, expected):
    client = FakeDeployClient()
    output = tmp_path / "dist"
    with pytest.raises(ElemctlError, match="name|uri"):
        deploy_from_sources(
            client, "app-1", "proj-1", project_dir=tmp_path / "missing-project",
            output_dir=output, **expected,
        )
    assert not output.exists()
    assert client.upload_kwargs is None and client.apply_calls == []


@pytest.mark.parametrize("expected", [
    {"expected_app_name": "demo-app"},
    {"expected_app_uri": "https://app.test/x"},
    {"expected_app_name": "demo-app", "expected_app_uri": "https://app.test/x"},
])
def test_deploy_continues_when_the_target_matches(project_factory, tmp_path, expected):
    client = FakeDeployClient()
    lines = []
    report = deploy_from_sources(
        client, "app-1", "proj-1", project_dir=project_factory(),
        output_dir=tmp_path / "dist", version="1.0-5", log=lines.append, **expected,
    )
    assert report.ok is True
    assert len(client.apply_calls) == 1
    assert any("demo-app" in line and "https://app.test/x" in line for line in lines)


def test_a_target_card_without_the_expected_field_is_refused(tmp_path):
    client = FakeDeployClient()
    client._uri = None
    with pytest.raises(ElemctlError, match="uri"):
        deploy_from_sources(
            client, "app-1", "proj-1", project_dir=tmp_path,
            expected_app_uri="https://app.test/x",
        )
    assert client.upload_kwargs is None and client.apply_calls == []


# -- verify_deploy name resolution, target info, rollback check & restore -------


def test_verify_deploy_resolves_application_name():
    seen = []

    class NamedClient(FakeDeployClient):
        def resolve_app_id(self, name_or_id):
            seen.append(name_or_id)
            if name_or_id == "demo-app":
                return "app-uuid-42"
            return name_or_id

        def get_app(self, app_id):
            assert app_id == "app-uuid-42"
            return self._card()

        def list_app_tasks(self, app_id=""):
            assert app_id == "app-uuid-42"
            return []

    client = NamedClient(applied_version="1.0-7", applied_version_id="asm-7")
    report = verify_deploy(client, "demo-app", expected_assembly_id="asm-7")
    assert seen == ["demo-app"]
    assert report.ok is True
    assert report.app_id == "app-uuid-42"


def test_deploy_report_includes_target_details(project_factory, tmp_path):
    class ConfiguredClient(FakeDeployClient):
        config = type("Cfg", (), {"base_url": "https://stand.test"})()

    client = ConfiguredClient(applied_version="1.0-1", applied_version_id="asm-777")
    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(),
        output_dir=tmp_path / "dist",
        version="1.0-1",
        app_id_source="flag",
        project_id_source="env",
        env_file=".env.test",
    )
    payload = report.to_dict()
    assert payload["target"] == {
        "app-id": "app-1",
        "app-name": "demo-app",
        "app-id-source": "flag",
        "project-id": "proj-1",
        "project-id-source": "env",
        "base-url": "https://stand.test",
        "env-file": ".env.test",
    }


def test_describe_archive_reports_path_sha256_commit_and_manifest(project_factory, tmp_path):
    import hashlib
    from elemctl.build import build_assembly, describe_archive
    from elemctl.errors import BuildError

    built = build_assembly(
        project_factory(), output_dir=tmp_path / "dist", version="1.0-10",
        branch="main", commit="deadbeef1234",
    )
    info = describe_archive(built.file)
    expected_sha = hashlib.sha256(built.file.read_bytes()).hexdigest()
    assert info["path"] == str(built.file.resolve())
    assert info["sha256"] == expected_sha
    assert info["manifest-version"] == "1.0-10"
    assert info["commit"] == "deadbeef1234"
    assert info["branch"] == "main"
    assert info["vendor"] == "acme"
    assert info["name"] == "crm"

    with pytest.raises(BuildError):
        describe_archive(tmp_path / "missing.xasm")


class RollbackFakeClient(FakeDeployClient):
    """Fake deploy client that models server build listing and card transitions."""

    def __init__(
        self,
        *,
        assemblies=None,
        card_project_id="proj-1",
        after_apply_version=None,
        after_apply_id=None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._assemblies = list(assemblies) if assemblies is not None else []
        self._card_project_id = card_project_id
        self._after_apply_version = after_apply_version
        self._after_apply_id = after_apply_id

    def list_assemblies(self, project_id):
        return list(self._assemblies)

    def _card(self):
        card = super()._card()
        if self._card_project_id:
            card["project"] = {"id": self._card_project_id}
        return card

    def ensure_running(self, app_id, log=None):
        if self._after_apply_version is not None:
            self._applied_version = self._after_apply_version
        if self._after_apply_id is not None:
            self._applied_version_id = self._after_apply_id
        return self._card()


def test_check_rollback_verifies_matching_archive_even_when_server_deleted_id(
    project_factory, tmp_path
):
    from elemctl.build import build_assembly
    from elemctl.deploy import check_rollback

    orig = build_assembly(
        project_factory(repo_name="r-orig"),
        output_dir=tmp_path / "orig",
        version="1.0-10",
        branch="main",
        commit="aaa111",
    )
    # Server already removed asm-old from the build list, and archive matches version.
    client = RollbackFakeClient(
        applied_version="1.0-10",
        applied_version_id="asm-old",
        assemblies=[],
    )
    check = check_rollback(
        client, "app-1", project_id="proj-1", rollback_archive=str(orig.file)
    )
    assert check.ready is True
    assert check.server_has_build is False
    assert check.can_restore_from_archive is True
    assert check.version_match is True
    assert check.archive["path"] == str(orig.file.resolve())
    assert len(check.archive["sha256"]) == 64
    assert check.archive["commit"] == "aaa111"
    assert check.warnings  # explains server deleted id and restore will upload under new id


def test_deploy_refuses_when_rollback_archive_commit_mismatches(project_factory, tmp_path):
    from elemctl.build import build_assembly

    wrong = build_assembly(
        project_factory(repo_name="r-wrong"),
        output_dir=tmp_path / "wrong",
        version="1.0-10",
        branch="main",
        commit="bbbb2222",
    )
    client = RollbackFakeClient(
        applied_version="1.0-10",
        applied_version_id="asm-old",
        assemblies=[{"id": "asm-old", "assembly-version": "1.0-10", "commit-id": "aaaa1111"}],
    )
    with pytest.raises(ElemctlError, match="aaaa1111"):
        deploy_from_sources(
            client,
            "app-1",
            "proj-1",
            project_dir=project_factory(repo_name="r-new"),
            output_dir=tmp_path / "dist",
            rollback_archive=str(wrong.file),
        )
    assert client.upload_kwargs is None
    assert client.apply_calls == []


def test_deploy_refuses_when_check_rollback_and_server_deleted_id_without_archive(
    project_factory, tmp_path
):
    client = RollbackFakeClient(
        applied_version="1.0-10",
        applied_version_id="asm-gone",
        assemblies=[],
    )
    with pytest.raises(ElemctlError, match="asm-gone"):
        deploy_from_sources(
            client,
            "app-1",
            "proj-1",
            project_dir=project_factory(),
            output_dir=tmp_path / "dist",
            check_rollback_ready=True,
        )
    assert client.upload_kwargs is None
    assert client.apply_calls == []


def test_deploy_succeeds_with_verified_rollback_archive_and_records_block(
    project_factory, tmp_path
):
    from elemctl.build import build_assembly

    orig = build_assembly(
        project_factory(repo_name="r-orig"),
        output_dir=tmp_path / "orig",
        version="1.0-10",
        branch="main",
        commit="aaaa1111",
    )
    client = RollbackFakeClient(
        applied_version="1.0-10",
        applied_version_id="asm-old",
        assemblies=[{"id": "asm-old", "assembly-version": "1.0-10", "commit-id": "aaaa1111"}],
        upload_response={"id": "asm-new", "assembly-version": "1.0-11"},
        after_apply_version="1.0-11",
        after_apply_id="asm-new",
    )
    report = deploy_from_sources(
        client,
        "app-1",
        "proj-1",
        project_dir=project_factory(repo_name="r-new"),
        output_dir=tmp_path / "dist",
        version="1.0-11",
        rollback_archive=str(orig.file),
    )
    assert report.ok is True
    rb = report.to_dict()["rollback"]
    assert rb["mode"] == "check"
    assert rb["ready"] is True
    assert rb["commit-match"] is True
    assert rb["archive"]["path"] == str(orig.file.resolve())
    assert rb["archive"]["commit"] == "aaaa1111"
    assert len(rb["archive"]["sha256"]) == 64


def test_restore_from_archive_when_server_deleted_previous_id_distinguishes_versions(
    project_factory, tmp_path
):
    from elemctl.build import build_assembly
    from elemctl.deploy import restore_from_archive

    orig = build_assembly(
        project_factory(repo_name="r-orig"),
        output_dir=tmp_path / "orig",
        version="1.0-10",
        branch="main",
        commit="cafe1234",
    )
    client = RollbackFakeClient(
        applied_version="1.0-11",
        applied_version_id="asm-temp",
        assemblies=[{"id": "asm-temp", "assembly-version": "1.0-11"}],
        upload_response={"id": "asm-restored", "assembly-version": "1.0-12"},
        after_apply_version="1.0-12",
        after_apply_id="asm-restored",
    )
    report = restore_from_archive(
        client,
        "app-1",
        orig.file,
        project_id="proj-1",
        previous_assembly_id="asm-old",
        expected_commit="cafe1234",
    )
    assert report.ok is True
    assert report.applied is True
    assert client.upload_kwargs["commit_id"] == "cafe1234"
    rb = report.to_dict()["rollback"]
    assert rb["mode"] == "restore"
    assert rb["restored-from"] == "archive"
    assert rb["previous-assembly-id"] == "asm-old"
    assert rb["previous-id-on-server"] is False
    assert rb["server-assembly-id"] == "asm-restored"
    assert rb["id-changed"] is True
    assert rb["manifest-version"] == "1.0-10"
    assert rb["server-version"] == "1.0-12"
    assert rb["renumbered"] is True
    assert rb["commit-matched"] is True
    assert rb["archive"]["path"] == str(orig.file.resolve())
    assert len(rb["archive"]["sha256"]) == 64


def test_restore_from_archive_refuses_commit_mismatch_before_upload(project_factory, tmp_path):
    from elemctl.build import build_assembly
    from elemctl.deploy import restore_from_archive

    orig = build_assembly(
        project_factory(repo_name="r-orig"),
        output_dir=tmp_path / "orig",
        version="1.0-10",
        branch="main",
        commit="wrong999",
    )
    client = RollbackFakeClient(assemblies=[])
    with pytest.raises(ElemctlError, match="cafe1234"):
        restore_from_archive(
            client,
            "app-1",
            orig.file,
            project_id="proj-1",
            previous_assembly_id="asm-old",
            expected_commit="cafe1234",
        )
    assert client.upload_kwargs is None
    assert client.apply_calls == []


def test_restore_from_archive_uses_existing_server_id_without_upload(project_factory, tmp_path):
    from elemctl.build import build_assembly
    from elemctl.deploy import restore_from_archive

    orig = build_assembly(
        project_factory(repo_name="r-orig"),
        output_dir=tmp_path / "orig",
        version="1.0-10",
        branch="main",
        commit="cafe1234",
    )
    client = RollbackFakeClient(
        applied_version="1.0-11",
        applied_version_id="asm-temp",
        assemblies=[{"id": "asm-old", "assembly-version": "1.0-10", "commit-id": "cafe1234"}],
        after_apply_version="1.0-10",
        after_apply_id="asm-old",
    )
    report = restore_from_archive(
        client,
        "app-1",
        orig.file,
        project_id="proj-1",
        previous_assembly_id="asm-old",
    )
    assert report.ok is True
    assert client.upload_kwargs is None
    rb = report.to_dict()["rollback"]
    assert rb["restored-from"] == "server-id"
    assert rb["previous-id-on-server"] is True
    assert rb["server-assembly-id"] == "asm-old"
    assert rb["id-changed"] is False
    assert rb["commit-matched"] is True


def test_check_rollback_for_extension_checks_extension_build_not_app_card(
    project_factory, tmp_path
):
    """An extension deploy checks the running build of that extension, not the main app card."""
    from elemctl.build import build_assembly
    from elemctl.deploy import check_rollback

    ext_dir = project_factory(
        repo_name="r-ext",
        vendor="acme",
        name="ext_extra",
        kind="Расширение",
    )
    ext_archive = build_assembly(
        ext_dir,
        output_dir=tmp_path / "ext-orig",
        version="1.0-2",
        branch="main",
        commit="ext00022",
    )

    class ExtensionRollbackClient(RollbackFakeClient):
        def __init__(self, ext_entries, **kwargs):
            super().__init__(**kwargs)
            self._ext_entries = ext_entries

        def list_app_extensions(self, app_id):
            return list(self._ext_entries)

    # App card points to main app build "app-main-9" (absent from extension project),
    # while extension runs "1.0-2" which IS listed in extension project as "ext-asm-2".
    client = ExtensionRollbackClient(
        ext_entries=[{
            "id": "ext-link-1",
            "project-id": "ext-proj-1",
            "vendor-name": "acme",
            "project-name": "ext_extra",
            "assembly-version": "1.0-2",
            "enabled": True,
        }],
        applied_version="2.0-9",
        applied_version_id="app-main-9",
        assemblies=[{"id": "ext-asm-2", "assembly-version": "1.0-2", "commit-id": "ext00022"}],
    )

    check = check_rollback(
        client,
        "app-1",
        project_id="ext-proj-1",
        project_dir=ext_dir,
        rollback_archive=str(ext_archive.file),
    )
    assert check.ready is True
    assert check.server_has_build is True
    assert check.previous_assembly_id == "ext-asm-2"
    assert check.previous_version == "1.0-2"
    assert check.commit_match is True

    # First-time extension deploy (not applied yet) is ready with a warning, not a refusal.
    fresh_client = ExtensionRollbackClient(
        ext_entries=[],
        applied_version="2.0-9",
        applied_version_id="app-main-9",
        assemblies=[],
    )
    fresh_check = check_rollback(
        fresh_client,
        "app-1",
        project_id="ext-proj-1",
        project_dir=ext_dir,
    )
    assert fresh_check.ready is True
    assert fresh_check.warnings


def test_check_rollback_rejects_archive_without_commit_when_needed(project_factory, tmp_path):
    """An archive missing CommitId is refused when running commit is known or server deleted id."""
    from elemctl.build import build_assembly
    from elemctl.deploy import check_rollback

    no_commit_archive = build_assembly(
        project_factory(repo_name="r-nocommit"),
        output_dir=tmp_path / "nc",
        version="1.0-10",
        branch="main",
        commit="",
    )

    # Case 1: running build has a known commit on the server.
    client_known = RollbackFakeClient(
        applied_version="1.0-10",
        applied_version_id="asm-old",
        assemblies=[{"id": "asm-old", "assembly-version": "1.0-10", "commit-id": "aaaa1111"}],
    )
    res1 = check_rollback(
        client_known, "app-1", project_id="proj-1", rollback_archive=str(no_commit_archive.file)
    )
    assert res1.ready is False
    assert res1.commit_match is False
    assert res1.problems

    # Case 2: server already deleted previous_id (previous_commit unknown) and archive has no commit.
    client_deleted = RollbackFakeClient(
        applied_version="1.0-10",
        applied_version_id="asm-gone",
        assemblies=[],
    )
    res2 = check_rollback(
        client_deleted, "app-1", project_id="proj-1", rollback_archive=str(no_commit_archive.file)
    )
    assert res2.ready is False
    assert res2.commit_match is False
    assert res2.problems


def test_check_rollback_allows_renumbered_archive_same_base_when_commit_unknown(
    project_factory, tmp_path
):
    """When server deleted previous id and commit is unknown, server renumbering does not fail."""
    from elemctl.build import build_assembly
    from elemctl.deploy import check_rollback

    # Local archive built as 1.0-1139, while server had renumbered it to 1.0-3.
    renumbered = build_assembly(
        project_factory(repo_name="r-renum"),
        output_dir=tmp_path / "renum",
        version="1.0-1139",
        branch="main",
        commit="cafe0001",
    )
    client = RollbackFakeClient(
        applied_version="1.0-3",
        applied_version_id="asm-gone",
        assemblies=[],
    )
    check = check_rollback(
        client, "app-1", project_id="proj-1", rollback_archive=str(renumbered.file)
    )
    assert check.ready is True
    assert check.can_restore_from_archive is True
    assert check.commit_match is None
    assert check.version_match is False
    assert any("1.0-1139" in w and "1.0-3" in w for w in check.warnings)

    # A different base version (2.0-1 vs 1.0-3) is still refused.
    wrong_base = build_assembly(
        project_factory(repo_name="r-wrong-base"),
        output_dir=tmp_path / "wrong-base",
        version="2.0-1",
        branch="main",
        commit="cafe0002",
    )
    bad = check_rollback(
        client, "app-1", project_id="proj-1", rollback_archive=str(wrong_base.file)
    )
    assert bad.ready is False
    assert bad.problems
