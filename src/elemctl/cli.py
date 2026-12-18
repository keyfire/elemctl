"""The elemctl command-line interface.

Output conventions: the result is JSON on stdout (ensure_ascii=False, indent 2);
the progress of long operations is lines on stderr; an error is JSON with an
error field on stderr and exit code 1.

--json turns that convention into a guarantee a script may lean on: while the
handler runs, stdout is swapped for stderr, so the only thing that can reach the
real stdout is the answer _emit prints there. A caller then parses stdout whole,
instead of hunting for the first brace in a stream where anything could have
printed a line of its own.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__, i18n, plugins
from .build import (
    build_assembly,
    find_project_dir,
    git_dirty_files,
    inspect_assembly,
    read_assembly_manifest,
    read_assembly_project,
)
from .client import (
    CALCULATION_RULE_FIELDS,
    CALCULATION_RULES_KEY,
    OIDC_SERVICE,
    SERVER_START_TIMEOUT,
    ElementClient,
    app_users_summary,
    applied_build,
    apps_summary,
    assembly_label,
    brief_app,
    brief_assemblies,
    brief_task,
    build_owner,
    builds_summary,
    extract_assembly_id,
    is_extension_project,
    landed_project,
    project_label,
    project_names,
    repeated_values,
    select_app_tasks,
    sign_in_hint,
    token_access_each,
    uploaded_project,
)
from .config import Config, ensure_env_file_exists
from .deploy import (
    check_rollback,
    deploy_from_sources,
    restore_from_archive,
    running_build,
    server_wait,
    uploaded_version,
    verify_deploy,
)
from .errors import ApiError, ConfigError, ElemctlError, PluginError
from .probe import cleanup_probe, cleanup_probes, probe_project
from .registry import ROUTE_NO_PROJECT_ID, ROUTE_PROJECT, remember_upload
from .versions import newest_first


def make_client(config):
    """The client factory; extracted so that the tests can substitute it."""
    return ElementClient(config)


# -- output --------------------------------------------------------------------


#: The real stdout while --json holds sys.stdout redirected to stderr; None otherwise.
_answer_stream = None


def _emit(data):
    """Print the answer and flush it immediately.

    Off a terminal Python block-buffers stdout, while stderr goes through right away - a
    caller who merges the streams (`2>&1`, or stderr=STDOUT, a plain way to capture "everything
    the tool printed" for a log) then saw a later _progress line overtake an _emit that ran
    first in the source, and a parser hunting for the first brace found a summary line instead.
    The flush is what makes the bytes leave in the order this function is called, regardless
    of where the caller sends them.
    """
    stream = _answer_stream or sys.stdout
    print(json.dumps(data, ensure_ascii=False, indent=2), file=stream)
    stream.flush()


@contextlib.contextmanager
def _json_only():
    """--json: only the answer reaches stdout, everything else goes to stderr.

    The promise is kept by the streams themselves rather than by discipline: a
    print of a plugin command, a warning of a library, a stray debug line - all of
    them land on stderr, because for the duration of the call sys.stdout IS stderr.
    _emit keeps writing to the real stdout, which is remembered here.
    """
    global _answer_stream
    _answer_stream = sys.stdout
    try:
        with contextlib.redirect_stdout(sys.stderr):
            yield
    finally:
        _answer_stream = None


#: True while --quiet holds the progress stream silent; see _silenced.
_quiet = False


@contextlib.contextmanager
def _silenced(quiet):
    """--quiet: no progress lines for the duration of the call.

    What stays is what a caller cannot do without: the answer on stdout and a failure on
    stderr with its exit code. The form of the answer does not change - --brief and --json
    are the keys for that - so a caller who merges the two streams into one gets the answer
    alone, in the form it would have had anyway. Warnings that go to the progress stream go
    quiet with it: the flag is a request not to be told.
    """
    global _quiet
    _quiet = bool(quiet)
    try:
        yield
    finally:
        _quiet = False


def _progress(message):
    if _quiet:
        return
    # stderr is already line-buffered on every supported Python, so this changes nothing in
    # practice - it is here so the order _emit relies on is an explicit guarantee in the code,
    # not an assumption about the interpreter's default that the next reader has to go verify.
    print(message, file=sys.stderr)
    sys.stderr.flush()


def _fail(payload):
    print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
    sys.stderr.flush()
    return 1


def _reconfigure_streams():
    """Switch the console output to UTF-8 - otherwise Cyrillic breaks on Windows."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError):
                pass


# -- configuration and identifier resolution -----------------------------------


def _config(args):
    return Config.from_env(
        env_file=args.env_file,
        base_url=args.base_url,
        client_id=args.client_id,
        client_secret=args.client_secret,
        timeout=args.timeout,
    )


def _require(explicit, fallback, what):
    """Take the explicit value or the one from the configuration; otherwise an error."""
    value = explicit or fallback
    if not value:
        raise ConfigError(i18n.t("cli.not-set", what=what))
    return value


def _require_with_source(explicit, fallback, what):
    """The same value plus where it came from: "flag" or "env".

    The source matters for the deploy report: a target taken from the environment
    is exactly the case in which one deploys to the wrong application without
    noticing, so it must not look the same as an explicitly given one.
    """
    if explicit:
        return explicit, "flag"
    if fallback:
        return fallback, "env"
    raise ConfigError(i18n.t("cli.not-set", what=what))


#: The connection options of the root parser: they configure the talk to the platform.
#: dest of the argument, the spelling the reader typed.
_CONNECTION_OPTIONS = (
    ("base_url", "--base-url"),
    ("client_id", "--client-id"),
    ("client_secret", "--client-secret"),
    ("env_file", "--env-file"),
    ("timeout", "--timeout"),
)


def _refuse_connection_options(args, command):
    """Refuse a command that works locally when it is given connection options.

    `build` and `inspect` never reach the platform: the archive is assembled from
    the sources on disk, and no version number is reserved on the server. The
    options used to be accepted and quietly dropped - and a call that carries
    `--env-file` LOOKS like a build bound to a stand, which twice left the reader
    asking whether the build talks to the server after all.

    A refusal rather than a warning, for three reasons. Nothing stops working:
    the options changed nothing, so the only calls it breaks are the ones that
    already meant something else. A warning would land on stderr, next to the
    progress lines, where a CI log buries it - and silence of exactly that kind is
    what caused the doubt. And the refusal answers the question the caller really
    had: it says outright that a local build does not go to the platform, and
    names the commands that do.

    Only the options are refused, never the environment: ELEMENT_* variables and a
    `.env` lying next to the project are always there, and a build must not depend
    on whether the developer has one.
    """
    given = [
        flag for attribute, flag in _CONNECTION_OPTIONS
        if getattr(args, attribute, None) not in (None, "")
    ]
    if given:
        raise ElemctlError(i18n.t(
            "cli.local-command-connection-options",
            command=command,
            options=", ".join(given),
        ))


def _ensure_clean_tree(project_dir):
    """Abort the work when the project directory has uncommitted changes.

    The check runs before the build and all the more before the upload:
    --require-clean promises that exactly the state of HEAD goes into the archive.
    An unavailable git is a refusal as well: in that case there is nothing to
    confirm a clean tree with.
    """
    directory = find_project_dir(project_dir)
    dirty = git_dirty_files(directory)
    if dirty is None:
        raise ElemctlError(i18n.t("cli.require-clean-no-git", dir=directory))
    if dirty:
        raise ElemctlError(
            i18n.t("cli.require-clean-dirty", dir=directory, count=len(dirty))
        )


# -- command handlers ----------------------------------------------------------


def cmd_token(args):
    client = make_client(_config(args))
    _emit({"token": client.token()})
    return 0


def cmd_apps_list(args):
    """The list of applications; the deleted ones are hidden unless asked for.

    A stand a few months old answers with hundreds of cards of which a handful are
    alive: the deleted ones stay in the platform list under the Deleted status, and
    the caller used to filter them out on its own. --include-deleted brings them
    back. The count line goes to stderr, not into the answer: a cut nobody is told
    about is a trap, while stdout has to stay the JSON array that scripts parse.
    Printed after the array, like builds list's own count line, so a caller
    capturing both streams as one still finds the answer first.
    """
    client = make_client(_config(args))
    listing = client.list_apps_counted(
        name=args.name or "",
        status=",".join(args.status or ()),
        include_deleted=args.include_deleted,
    )
    apps = listing["items"]
    if args.brief:
        apps = [brief_app(app) for app in apps if isinstance(app, dict)]
    _emit(apps)
    _progress(apps_summary(listing))
    return 0


def cmd_apps_get(args):
    """The card of an application, plus the branch and the commit of the build it runs.

    The card names the applied build by id alone, and with several sessions deploying to
    one stand the question was whose build that is: `applied-build` answers it from the
    build card or from the local registry of uploads.
    """
    config = _config(args)
    client = make_client(config)
    app_id = _require(_app_ref(args), config.app_id, i18n.t("cli.require.app-id-arg"))
    card = client.get_app(client.resolve_app_id(app_id))
    if isinstance(card, dict):
        card = {**card, "applied-build": applied_build(client, card)}
    _emit(card)
    return 0


def cmd_apps_find(args):
    """Look an application up by name. A missing application is an answer, not an error.

    The exit code is 0 in both cases: the found field carries the verdict. A non-zero exit
    code means the request itself failed (no access, network, configuration) and comes with
    JSON carrying an error field on stderr - otherwise the caller cannot tell "there is no
    stand" from "we failed to ask".

    Deleted applications (status Deleted) are skipped by default, so that the id found is fit
    for work; the --include-deleted flag brings the search back to all the applications.
    """
    client = make_client(_config(args))
    app = client.find_app(args.name, include_deleted=args.include_deleted)
    if app is None:
        _emit({"id": None, "found": False})
        return 0
    _emit({"id": app.get("id"), "found": True})
    return 0


def _verification_wanted(args):
    """Whether a freshly created application has to be verified.

    Waiting means verifying: an application that came up Running on the PREVIOUS
    build is not the application that was asked for, and the status does not say
    so. --verify asks for the check on its own (and waits, because there is
    nothing to check on an application still being created), --no-verify brings
    back the plain wait for whoever wants the old behaviour.
    """
    if getattr(args, "no_verify", False):
        return False
    return bool(getattr(args, "verify", False) or args.wait)


def _create_app_from_args(client, config, args):
    """Create an application from the creation flags; return (card, report, broken).

    The logic shared by apps create and apps ensure. The source is the given
    assembly (--version-id), the project's latest assembly (--latest-build) or
    the project as a whole (--project-id, which risks an empty skeleton). With
    --wait it waits until the application is ready and checks that the assembly
    asked for is the one the application really runs; report is None when no
    check ran (no --wait and no --verify, or the card carries no id).

    broken is the error that ended the wait or the check, None when they finished.
    The application exists from the moment the create answered, so a wait that
    breaks off must not take the id along: the error is returned beside the card
    rather than raised past it, and the caller puts both into the answer.
    """
    project_id = args.project_id or config.project_id
    version_id = args.version_id

    if version_id and project_id:
        project_id = _source_project(
            client, project_id, version_id, project_from_env=not args.project_id
        )

    if args.latest_build and not version_id:
        if not project_id:
            raise ConfigError(i18n.t("cli.latest-build-needs-project"))
        latest = client.latest_assembly(project_id)
        if latest is None:
            raise ElemctlError(
                i18n.t("cli.project-has-no-builds", project_id=project_id)
            )
        version_id = extract_assembly_id(latest)

    kwargs = {
        "development_mode": not args.no_dev_mode,
        "space_id": args.space_id or config.space_id or None,
        "technology_version": args.tech_version or None,
    }
    started_at = datetime.now(timezone.utc)
    if version_id:
        card = client.create_app(args.name, project_version_id=version_id, **kwargs)
    elif project_id:
        _progress(i18n.t("cli.whole-project-source-warning"))
        card = client.create_app(args.name, image_id=project_id, **kwargs)
    else:
        raise ConfigError(i18n.t("cli.app-source-required"))

    verify = _verification_wanted(args)
    if not (args.wait or verify):
        return card, None, None
    app_id = (card or {}).get("id")
    if not app_id:
        return card, None, None
    try:
        card = client.wait_app_ready(app_id, log=_progress)
        if not verify:
            return card, None, None
        report = verify_deploy(
            client,
            app_id,
            expected_assembly_id=version_id or "",
            since=started_at,
            log=_progress,
        )
    except ElemctlError as error:
        _progress(i18n.t("cli.wait-broken", app_id=app_id, error=error))
        command = f"elemctl verify-deploy {app_id}"
        if version_id:
            command += f" --version-id {version_id}"
        _progress(i18n.t("cli.wait-broken-next", command=command))
        return card, None, error
    return card, report, None


def _error_payload(error):
    """An error as the JSON the CLI prints for one: the details of an api error kept."""
    return error.to_dict() if isinstance(error, ApiError) else {"error": str(error)}


def _source_project(client, project_id, version_id, *, project_from_env):
    """The project the source assembly is checked against; refuse when no project has it.

    The platform deletes the builds nobody uses, and a create from such a build is answered
    with a bare 400 "Can't create application". That reads like a limit on the number of
    applications, so the build list of the project is read before anything is created.

    The project may not be the one the assembly belongs to: a build uploaded without a
    project id sits in the project the server picked for it, while ELEMENT_PROJECT_ID names
    the project the stand works with. Such a build used to be refused as a deleted one. So an
    assembly the project does not list is looked for in the other projects of the stand
    (build_owner). A project from ELEMENT_PROJECT_ID is only a default, and it gives way to
    the project of the assembly, with a line saying so. A project named by --project-id is
    not replaced behind the caller's back: the refusal names the project the assembly is in.

    When no project lists the assembly, the refusal names the real cause and the build that a
    running application of the project runs. When the other projects could not be read, it
    says where the project came from, so a build of another project is not taken for a
    deleted one without a word.
    """
    instead = client.missing_source(project_id, version_id)
    if instead is None:
        return project_id
    owner, searched = build_owner(client, project_id, version_id)
    if owner is not None:
        if project_from_env:
            _progress(i18n.t(
                "cli.source-project-found", build=version_id, project=project_id,
                owner=project_label(owner),
            ))
            return str(owner.get("id"))
        raise ElemctlError(i18n.t(
            "cli.source-other-project", build=version_id, project=project_id,
            owner=project_label(owner), owner_id=owner.get("id"),
        ))
    parts = [i18n.t("client.source-missing", assembly=version_id, project=project_id)]
    if instead.get("version-id"):
        parts.append(i18n.t(
            "cli.source-instead", app=instead.get("app") or instead.get("app-id"),
            build=assembly_label(instead["version-id"], instead.get("version")),
        ))
    else:
        parts.append(i18n.t("cli.source-latest"))
    if searched:
        parts.append(i18n.t("client.source-nowhere"))
    elif project_from_env:
        parts.append(i18n.t("cli.source-project-from-env"))
    raise ElemctlError(". ".join(parts))


def _report_sign_in(card):
    """Say out loud how to sign in to the application; return the same as a field.

    A stand nobody can get into is not a ready stand, and the way in is not
    guessable: the accounts used elsewhere do not work in a fresh application
    (client.sign_in_hint). The text goes to stderr, where the rest
    of the progress goes, and the machine-readable twin goes into the JSON - an
    agent reading only stdout must learn it too.
    """
    hint = sign_in_hint(card)
    _progress(hint["hint"])
    _progress(hint["note"])
    return hint


def cmd_apps_create(args):
    """Create an application and, when asked to wait, prove it runs the right build.

    Waiting alone is not proof: an apply that fails is rolled back by the platform
    to the previous build, and the fresh application comes up Running all the same.
    That is why --wait now verifies as well and answers with a non-zero exit code
    when the check does not pass; --no-verify keeps the plain wait.
    """
    config = _config(args)
    client = make_client(config)
    card, report, broken = _create_app_from_args(client, config, args)
    hint = _report_sign_in(card)
    answer = {**card, "sign-in": hint} if isinstance(card, dict) else card
    if report is not None and isinstance(answer, dict):
        answer["verify"] = report.to_dict()
    if broken is not None:
        if isinstance(answer, dict):
            answer["wait-error"] = _error_payload(broken)
        _emit(answer)
        return 1
    _emit(answer)
    return 0 if report is None or report.ok else 1


def _apply_and_verify(client, app_id, version_id):
    """Apply the assembly, wait for the application and check that it really landed.

    Applying is not a fact until it is verified: on a failure the platform silently
    rolls the application back to the previous build and starts it, so a status of
    Running says nothing about the assembly that was asked for.
    """
    started_at = datetime.now(timezone.utc)
    client.apply_build(app_id, image_id=version_id, log=_progress)
    _progress(i18n.t("cli.apply.started", version_id=version_id))
    client.ensure_running(app_id, log=_progress)
    return verify_deploy(
        client, app_id, expected_assembly_id=version_id, since=started_at, log=_progress
    )


def cmd_apps_apply(args):
    """Apply an already uploaded assembly to an application and verify the result."""
    config = _config(args)
    client = make_client(config)
    app_id = client.resolve_app_id(
        _require(_app_ref(args), config.app_id, i18n.t("cli.require.app-id-arg"))
    )
    project_id = getattr(args, "project_id", None) or config.project_id or ""
    restore_archive = getattr(args, "restore_archive", None) or ""
    if restore_archive:
        report = restore_from_archive(
            client,
            app_id,
            restore_archive,
            project_id=project_id,
            previous_assembly_id=args.version_id,
            expected_commit=getattr(args, "expected_commit", None) or "",
            env_file=args.env_file or "",
            log=_progress,
        )
        _emit(report.to_dict())
        return 0 if report.ok else 1

    rollback_report = None
    rollback_archive = getattr(args, "rollback_archive", None) or ""
    if getattr(args, "check_rollback", False) or rollback_archive:
        rb = check_rollback(
            client,
            app_id,
            project_id=project_id,
            rollback_archive=rollback_archive,
            log=_progress,
        )
        if not rb.ready:
            raise ElemctlError("; ".join(rb.problems))
        rollback_report = rb.to_dict()

    report = _apply_and_verify(client, app_id, args.version_id)
    if rollback_report is not None:
        report.rollback = rollback_report
    _emit(report.to_dict())
    return 0 if report.ok else 1


def cmd_verify_deploy(args):
    """Check that a build really landed on an application - without deploying anything.

    The apply of a failed build is rolled back by the platform silently: the
    application goes on running the previous build, and its status says Running all
    the same. The proof is the pair "the applied build id equals the uploaded one"
    plus the application tasks in an error status, whose error-message carries the
    file and the line of the compilation error. The library and the MCP tool have
    done this since the beginning; a script that creates an application in CI had to
    reproduce it out of `apps get` and `tasks list` by hand.
    """
    config = _config(args)
    client = make_client(config)
    app_id = client.resolve_app_id(
        _require(_app_ref(args), config.app_id, i18n.t("cli.require.app-id-arg"))
    )
    since = datetime.now(timezone.utc) - timedelta(minutes=max(0, args.since_minutes))
    report = verify_deploy(
        client,
        app_id,
        expected_version=args.expected_version or "",
        expected_assembly_id=args.version_id or "",
        since=since,
        log=_progress,
    )
    _emit(report.to_dict())
    return 0 if report.ok else 1


def cmd_apps_ensure(args):
    """Idempotently bring an application with the given name into existence.

    It looks the application up by the rules of apps find (deleted ones, in
    status Deleted, do not count): if it is already there - it does nothing and
    returns created: false; if it is not - it creates one from the creation flags
    and returns created: true. An existing application is never re-created:
    delete + create give a new URL and break the external links to the previous
    one. The exit code is 0 in both cases; a failed request is JSON with an error
    field on stderr and exit code 1.

    The creation flags act on creation alone, and --version-id is one of them.
    That silence cost a stand: ensure over an existing application answered
    created: false and exit code 0 while the assembly stayed the previous one,
    and nothing in the answer said so. Now the answer carries applied - whether
    the application runs the requested assembly - and, when it does not, names
    the way to bring it there; with --apply the same run does it.

    Both answers end with the way into the application (the sign-in field and
    the same on stderr): the caller of ensure is usually raising a stand, and a
    stand nobody can sign in to is not raised yet.

    A created application used to answer applied: true on trust alone - it was
    created from the assembly, so what else could it be running? A failed apply,
    rolled back to the previous build without a word. With --wait (or --verify)
    the field now carries a checked verdict and a verify report beside it.

    A wait that breaks off keeps the answer: the id of the created application,
    applied: null, since nothing was checked, and wait-error with the reason,
    exit code 1. It used to end with a bare network error, and the id of an
    application that came up minutes later had to be looked up by its name.
    """
    config = _config(args)
    client = make_client(config)
    started_at = datetime.now(timezone.utc)
    existing = client.find_app(args.name)
    if existing is not None:
        answer = {
            "id": existing.get("id"),
            "created": False,
            "sign-in": _report_sign_in(existing),
        }
        answer.update(_ensure_build_state(client, existing, args, since=started_at))
        _emit(answer)
        # An existing application whose build merely DIFFERS is still exit code 0:
        # ensure did what it was asked and said what it found. A verification that
        # ran and did not pass is another matter - that one has to reach a script.
        return _verify_exit_code(answer)
    card, report, broken = _create_app_from_args(client, config, args)
    answer = {
        "id": (card or {}).get("id"),
        "created": True,
        "applied": _created_applied(report, broken),
        "sign-in": _report_sign_in(card),
    }
    if report is not None:
        answer["verify"] = report.to_dict()
    if broken is not None:
        answer["wait-error"] = _error_payload(broken)
        _emit(answer)
        return 1
    _emit(answer)
    return _verify_exit_code(answer)


def _created_applied(report, broken):
    """The applied verdict of a created application: checked, on trust, or unknown (None).

    A wait that broke off checked nothing, so the answer claims nothing either.
    """
    if broken is not None:
        return None
    return True if report is None else bool(report.ok)


def _verify_exit_code(answer):
    """1 when a verification ran and did not pass, 0 otherwise."""
    report = answer.get("verify") if isinstance(answer, dict) else None
    if isinstance(report, dict) and not report.get("ok"):
        return 1
    return 0


def _ensure_build_state(client, existing, args, *, since=None):
    """What ensure has to say about the ASSEMBLY of an application it did not create.

    Nothing when no assembly was asked for - ensure was then about existence alone.
    The card of the application answers the main question - which assembly it runs -
    and when it names the requested one the comparison costs no requests; --verify
    adds the rest of the check (the application tasks and the uri) to it.

    The card names the build of the application alone, so a build it does not name is
    looked up among the builds of the extension projects, the way `verify-deploy` does
    it: an applied extension used to be answered with applied: false. The extension of
    such a build is then judged by the extensions of the application (Console API 2.1).
    """
    requested = str(args.version_id or "")
    if not requested:
        return {}
    app_id = str(existing.get("id") or "")
    state = running_build(client, app_id, requested, card=existing)
    if state.lookup_error:
        _progress(i18n.t(
            "deploy.extension-lookup-failed", build=requested, error=state.lookup_error
        ))
    if state.applied:
        if state.extension_project_id:
            _progress(i18n.t(
                "cli.ensure.extension-already", requested=requested,
                extension=state.extension_name,
            ))
        else:
            _progress(i18n.t("cli.ensure.build-already", requested=requested))
        if state.disabled:
            _progress(i18n.t("deploy.extension-disabled", extension=state.extension_name))
        if not getattr(args, "verify", False):
            return state.fields()
        report = verify_deploy(
            client, app_id, expected_assembly_id=requested, since=since, log=_progress
        )
        return {**state.fields(), "applied": bool(report.ok), "verify": report.to_dict()}
    if args.apply:
        report = _apply_and_verify(client, app_id, requested)
        return {"applied": bool(report.ok), "verify": report.to_dict()}
    _progress(_ensure_differs_line(state, requested, app_id))
    return state.fields()


def _ensure_differs_line(state, requested, app_id):
    """The progress line of ensure over an application that does not run the build asked for."""
    if not state.extension_project_id:
        return i18n.t(
            "cli.ensure.build-differs",
            applied=state.version_id or i18n.t("deploy.unknown"),
            requested=requested,
            app_id=app_id,
        )
    if state.applied is None:
        key = "cli.ensure.extension-unverifiable"
    elif state.extension is None:
        key = "cli.ensure.extension-missing"
    else:
        key = "cli.ensure.extension-differs"
    applied = (
        assembly_label(state.version_id, state.version) if state.version_id
        else state.version or i18n.t("deploy.unknown")
    )
    return i18n.t(
        key, extension=state.extension_name, project=state.extension_project_id,
        applied=applied, requested=requested, app_id=app_id,
    )


def cmd_apps_delete(args):
    client = make_client(_config(args))
    app_id = client.resolve_app_id(_app_ref(args))
    response = client.delete_app(app_id)
    _emit(response if response is not None else {"deleted": True, "app-id": app_id})
    return 0


def cmd_apps_debug(args):
    config = _config(args)
    client = make_client(config)
    app_id = _require(_app_ref(args), config.app_id, i18n.t("cli.require.app-id-arg"))
    _emit(client.get_debug_info(client.resolve_app_id(app_id)) or {})
    return 0


def cmd_apps_start(args):
    config = _config(args)
    client = make_client(config)
    app_id = _require(_app_ref(args), config.app_id, i18n.t("cli.require.app-id-arg"))
    app_id = client.resolve_app_id(app_id)
    response = client.start_app(app_id)
    _emit(response if response is not None else {"ok": True, "app-id": app_id})
    return 0


def cmd_apps_stop(args):
    config = _config(args)
    client = make_client(config)
    app_id = _require(_app_ref(args), config.app_id, i18n.t("cli.require.app-id-arg"))
    app_id = client.resolve_app_id(app_id)
    response = client.stop_app(app_id)
    _emit(response if response is not None else {"ok": True, "app-id": app_id})
    return 0


def cmd_apps_convert(args):
    config = _config(args)
    client = make_client(config)
    app_id = _require(_app_ref(args), config.app_id, i18n.t("cli.require.app-id-arg"))
    app_id = client.resolve_app_id(app_id)
    response = client.convert_app(app_id)
    if args.wait:
        card = client.wait_app_converted(app_id, log=_progress)
        _emit(card)
        return 0
    _emit(response if response is not None else {"ok": True, "app-id": app_id})
    return 0


def cmd_apps_users(args):
    """Who is connected to an application: the users GET /applications/{id}/users lists.

    Until this command the list was seen only inside a refusal of `apps token-access`, which
    names the connected users when the one asked for is not among them. The command only
    reads, so the application defaults to ELEMENT_APP_ID the way `apps get` does. The count
    line goes to stderr after the answer, like the count lines of the other listings.
    """
    config = _config(args)
    client = make_client(config)
    app_id = _require(_app_ref(args), config.app_id, i18n.t("cli.require.app-id-arg"))
    users = client.list_app_users(client.resolve_app_id(app_id))
    _emit(users)
    _progress(app_users_summary(users))
    return 0


def cmd_apps_token_access(args):
    """Access of a user to the HTTP services of an application by a token: read or switch.

    The application has to be named: the switch opens the services of an application to a
    token, and ELEMENT_APP_ID names the working one - the same reason `apps delete` takes no
    default. --user is a login, a presentation or a user id; without it the command speaks
    about the account elemctl signs in with. Without --enable or --disable it only reads, and
    after a switch the flag in the answer is the one read back from the platform.

    --user may be repeated. Then every user is read or switched in turn and gets an entry of
    its own (token_access_each), a user that fails does not stop the rest, and the exit code
    is 1 when any of them failed. One --user, or none, answers the way it always did.
    """
    reference = _app_ref(args)
    if not reference:
        raise ConfigError(i18n.t("cli.not-set", what=i18n.t("cli.require.app-ref")))
    if args.enable and args.disable:
        raise ElemctlError(i18n.t("cli.enable-disable-conflict"))
    client = make_client(_config(args))
    enabled = True if args.enable else False if args.disable else None
    app_id = client.resolve_app_id(reference)
    users = repeated_values(args.user)
    if len(users) < 2:
        _emit(client.token_access(app_id, user=users[0] if users else "", enabled=enabled))
        return 0
    answer = token_access_each(client, app_id, users, enabled=enabled)
    _emit(answer)
    return 0 if answer["ok"] else 1


def cmd_apps_export(args):
    """The build the application runs, saved to a file.

    The command only reads the server, so the application defaults to ELEMENT_APP_ID the way
    `apps get` does. A server without the method is refused with the reason.
    """
    config = _config(args)
    client = make_client(config)
    app_id = _require(_app_ref(args), config.app_id, i18n.t("cli.require.app-id-arg"))
    _emit(client.export_app(client.resolve_app_id(app_id), output=args.output or ""))
    return 0


def cmd_apps_export_extension(args):
    """The build of an extension applied to an application, saved to a file.

    The method lives in Console API 2.1 alone; a server older than it is refused with the
    reason. The extension is looked up among those the application has before anything is
    exported, so a miss is named together with the extensions that are there. The command
    only reads the server, so the application defaults to ELEMENT_APP_ID the way `apps get`
    does.
    """
    config = _config(args)
    client = make_client(config)
    app_id = _require(_app_ref(args), config.app_id, i18n.t("cli.require.app-id-arg"))
    _emit(client.export_extension(
        client.resolve_app_id(app_id), args.extension, output=args.output or ""
    ))
    return 0


def cmd_spaces_list(args):
    client = make_client(_config(args))
    _emit(client.list_spaces())
    return 0


def cmd_projects_list(args):
    client = make_client(_config(args))
    _emit(client.list_projects(name=args.name or "", include_deleted=args.include_deleted))
    return 0


def cmd_projects_get(args):
    config = _config(args)
    client = make_client(config)
    project_id = _require(
        args.project_id, config.project_id, i18n.t("cli.require.project-id-arg")
    )
    _emit(client.get_project(project_id))
    return 0


def cmd_projects_delete(args):
    client = make_client(_config(args))
    response = client.delete_project(args.project_id)
    _emit(response if response is not None else {"deleted": True, "project-id": args.project_id})
    return 0


def cmd_builds_list(args):
    """The project's assemblies, newest first and limited by default.

    Printing them all made the answer to "which commit is the applied build from"
    a matter of piping through head and hoping the right card made the cut. The
    default shows the latest ten; --limit 0 brings the whole answer back.

    Neither cut is silent, and there are two of them. The tool's own is the limit.
    The platform's is its housekeeping: it deletes the builds nobody uses, whatever
    their age, whenever an application of the project finishes applying a build, so a
    listing is not the project's history - it is what survived. The
    count line says which of the two the reader is looking at (builds_summary reads
    that off the gaps in the build numbering), and it is printed always - after the
    answer, the same order apps list uses: a listing without it was read as "the
    project has exactly these builds", and a caller capturing the two streams as one
    must still find the answer first.
    """
    config = _config(args)
    client = make_client(config)
    project_id = _require(
        args.project_id, config.project_id, i18n.t("cli.require.project-id-flag")
    )
    assemblies = newest_first(client.list_assemblies(project_id))
    shown = assemblies
    truncated = args.limit > 0 and len(assemblies) > args.limit
    if truncated:
        shown = assemblies[: args.limit]
    # Counted before --brief reshapes the cards: the whole answer, not the cut one -
    # what the platform left out is judged by the numbering of everything it did
    # return, and the count of a card does not change when its fields do.
    shown_count = len(shown)
    if args.brief:
        # The branch and the commit from the card, or from the local registry of uploads
        # where the platform left them empty - with the source named beside each.
        shown = brief_assemblies(shown)
    _emit(shown)
    if truncated:
        _progress(i18n.t("cli.builds-list-truncated"))
    # The housekeeping leaves an extension project alone, and the line says so for one.
    extension = is_extension_project(client, project_id)
    _progress(builds_summary(assemblies, shown_count, extension=extension))
    return 0


def cmd_builds_get(args):
    config = _config(args)
    client = make_client(config)
    project_id = _require(
        args.project_id, config.project_id, i18n.t("cli.require.project-id-flag")
    )
    _emit(client.get_assembly(project_id, args.version))
    return 0


def _upload_target(args, config):
    """The target project of the upload and the source of that choice.

    The sources: "flag" - the --project-id flag, "env" - ELEMENT_PROJECT_ID from
    the environment or the .env file, None - no project is set, the platform will
    create a new one. The --new-project flag switches the binding from the
    environment off; together with --project-id it is contradictory, which is a
    call error.
    """
    if args.new_project:
        if args.project_id:
            raise ElemctlError(i18n.t("cli.upload-new-project-conflict"))
        return None, None
    if args.project_id:
        return args.project_id, "flag"
    if config.project_id:
        return config.project_id, "env"
    return None, None


def _upload_name_mismatch(client, project_id, file_path):
    """The names of the assembly and of the target project when they differ.

    The console shows the project under the name of the LAST uploaded assembly, so
    a foreign assembly renames the project and its group. Returns None when the
    names match or when they cannot be compared: not being able to compare is no
    proof of danger, and an unreadable manifest or an unreachable project card must
    not stand in the way of an upload.

    Compared is what the console actually shows against what this archive would put
    there - the PRESENTATION of its project descriptor. The technical name of the
    manifest is a different thing: a project named `crm` is shown as "Acme CRM",
    and comparing those two called every correct upload a rename and refused
    it. The manifest name answers only when the archive carries no descriptor.
    """
    try:
        identity = read_assembly_project(file_path)
        assembly_name = identity["presentation"] or identity["name"]
        project_card = client.get_project(project_id) or {}
        project_name = (project_card.get("name") or "").strip()
    except Exception:
        return None
    if not assembly_name or not project_name or assembly_name == project_name:
        return None
    return {"assembly": assembly_name, "project": project_name, "project_id": project_id}


def _archive_manifest(file_path):
    """The manifest of an archive about to be uploaded, {} when it cannot be read.

    The upload does not depend on it: an archive the server refuses is refused by the
    server, with its own words.
    """
    try:
        return read_assembly_manifest(file_path)
    except (ElemctlError, OSError):
        return {}


def _project_snapshot(client):
    """The projects ahead of an upload without a project id, {id: name}; None when unreadable.

    The snapshot tells what the upload did to the project the server picked: created it,
    found it, or found it and renamed it. Not being able to read it costs that verdict and
    never the upload.
    """
    try:
        return project_names(client)
    except ElemctlError:
        return None


def _landed_project(client, answer, before, file_path):
    """The project an upload without a project id went into, for the answer and for stderr.

    The answer of the server names it, and an answer that does not is followed by a search
    of the build lists (uploaded_project). The build is on the server by then, so a search
    that fails costs the name of the project and never the upload. The Ид it was found by is
    the one of the archive when the answer does not repeat it.
    """
    try:
        landed = uploaded_project(client, answer, before)
    except ElemctlError:
        landed = landed_project(answer, before)
    if not landed["configuration-id"]:
        # An archive that is no zip at all is a BuildError of the manifest reader.
        try:
            landed["configuration-id"] = read_assembly_project(file_path)["id"]
        except (ElemctlError, OSError):
            pass
    return landed


def _report_landed_project(landed, assembly_id):
    """Say on stderr where the server put a build uploaded without a project id.

    Such an upload went quiet about it: the answer printed `project-id: null`, while the
    server had created a project for the build, or had found one by the Ид of Проект.yaml
    and renamed it after the build - the group too, and for good, since deleting the build
    does not bring the name back.
    """
    if not landed["id"]:
        _progress(i18n.t("cli.upload-project-unknown", assembly=assembly_id or "-"))
        return
    if landed["found-by"] == "build-list":
        _progress(i18n.t("cli.upload-project-by-build-list"))
    project = project_label(landed)
    if landed["renamed-from"]:
        _progress(i18n.t(
            "cli.upload-project-renamed", project_id=landed["id"],
            former=landed["renamed-from"], name=landed["name"],
        ))
    elif landed["created"]:
        _progress(i18n.t("cli.upload-project-created", project=project))
    elif landed["created"] is False:
        _progress(i18n.t("cli.upload-project-found", project=project))
    else:
        _progress(i18n.t("cli.upload-project-landed", project=project))


def cmd_builds_upload(args):
    config = _config(args)
    client = make_client(config)
    file_path = Path(args.file)
    if not file_path.is_file():
        raise ElemctlError(i18n.t("cli.build-file-not-found", path=file_path))
    project_id, project_id_source = _upload_target(args, config)
    if project_id_source == "env":
        _progress(i18n.t("cli.upload-target-from-env", project_id=project_id))
    before = None
    if project_id:
        # A name mismatch is far more often a slip than an intent: the target came from
        # ELEMENT_PROJECT_ID, and the assembly is someone else's. Until now the mismatch
        # was only printed a moment before the irreversible act, and in the flow that reads
        # as a hint rather than as a fork - so it now takes an explicit --force-rename.
        mismatch = _upload_name_mismatch(client, project_id, file_path)
        if mismatch and not args.force_rename:
            raise ElemctlError(i18n.t("cli.upload-name-mismatch", **mismatch))
        if mismatch:
            _progress(i18n.t("cli.upload-name-mismatch-forced", **mismatch))
    else:
        # The server picks the project by the Ид of the descriptor, and no method finds a
        # project by that Ид, so nothing can be compared before the upload. The projects as
        # they are now tell afterwards what the upload did to the one it went into.
        before = _project_snapshot(client)
    # The branch and the commit live in the MANIFEST inside the archive - the build wrote
    # them there. The commit also goes along as `commit-id`, which the server puts on the
    # card of an assembly uploaded into an existing project; the branch the platform does
    # not keep, and the local registry remembers it with the rest of the upload.
    manifest = _archive_manifest(file_path)
    response = client.upload_assembly(
        file_path.read_bytes(),
        project_id=project_id,
        space_id=args.space_id or config.space_id or None,
        commit_id=(manifest.get("CommitId") or "").strip() or None,
    )
    answer = response if isinstance(response, dict) else {}
    given = uploaded_version(answer)
    built = str(manifest.get("Version") or "")
    if given and built and given != built:
        # An upload into a project is numbered by the server, whatever the archive says.
        _progress(i18n.t("deploy.renumbered", built=built, given=given))
    landed = None
    if not project_id:
        landed = _landed_project(client, answer, before, file_path)
        _report_landed_project(landed, extract_assembly_id(answer))
    warning = remember_upload(
        assembly_id=extract_assembly_id(answer),
        project_id=project_id or (landed or {}).get("id"),
        version=answer.get("assembly-version") or manifest.get("Version"),
        branch=manifest.get("BranchName"),
        commit=manifest.get("CommitId"),
        # An archive says nothing about the tree it was built from.
        dirty=None,
        project_dir=None,
        file=file_path.resolve(),
        stand=config.base_url,
        command="builds upload",
        # An upload without a project id keeps the number of its archive - the jump
        # `builds list` tells from a deletion.
        route=ROUTE_PROJECT if project_id else ROUTE_NO_PROJECT_ID,
    )
    if warning:
        _progress(warning)
    result = {
        "assembly-id": extract_assembly_id(response),
        "project-id": project_id,
        "project-id-source": project_id_source,
    }
    if landed is not None:
        # The project the server picked: an agent reads the id here, not in the raw answer,
        # and `apps create --project-id` takes it as it is.
        result["project-id"] = landed["id"] or None
        result["project-id-source"] = "server" if landed["id"] else None
        result["project"] = landed
    result["response"] = response
    _emit(result)
    return 0


def cmd_builds_delete(args):
    config = _config(args)
    client = make_client(config)
    project_id = _require(
        args.project_id, config.project_id, i18n.t("cli.require.project-id-flag")
    )
    response = client.delete_assembly(project_id, args.version)
    _emit(response if response is not None else {"deleted": True, "version": args.version})
    return 0


def _build_result_dict(result):
    """The dictionary of the build result for the JSON output.

    The version is given as separate fields, so that CI does not have to dig it
    out of the file name; version-source answers the question "where it came from".
    """
    return {
        "file": str(result.file),
        "name": result.name,
        "vendor": result.vendor,
        "version": result.version,
        "version-source": result.version_source,
        "kind": result.kind,
        "branch": result.branch,
        "commit": result.commit,
        "dirty": None if result.dirty_files is None else bool(result.dirty_files),
        "skipped-files": list(result.skipped_files),
    }


def cmd_build(args):
    _refuse_connection_options(args, "build")
    if args.require_clean:
        _ensure_clean_tree(args.project_dir)
    result = build_assembly(
        args.project_dir,
        output_dir=args.output,
        version=args.build_version or "",
        last_build_version=args.last_build or "",
        branch=args.branch,
        commit=args.commit,
        kind=args.kind or "",
    )
    if result.skipped_files:
        # The JSON carries the list; the warning goes to the progress stream, where
        # a person actually sees it.
        _progress(i18n.t(
            "deploy.skipped-files",
            count=len(result.skipped_files),
            files=", ".join(result.skipped_files[:5]),
        ))
    _emit(_build_result_dict(result))
    return 0


def cmd_inspect(args):
    _refuse_connection_options(args, "inspect")
    _emit(inspect_assembly(args.file))
    return 0


def _dry_run_target(args):
    """The target a real deploy would take, for the --dry-run report.

    Softly: --dry-run only builds an archive and must keep working without any
    configuration at all, so an unreadable .env leaves the target fields empty
    instead of failing the build.
    """
    try:
        config = _config(args)
    except ConfigError:
        return {}
    app_id = args.app_id or config.app_id or ""
    project_id = args.project_id or config.project_id or ""
    app_id_source = "flag" if args.app_id else "env" if app_id else ""
    project_id_source = "flag" if args.project_id else "env" if project_id else ""
    base_url = getattr(config, "base_url", "") or ""
    env_file = getattr(args, "env_file", None) or ""
    return {
        "app-id": app_id,
        "app-id-source": app_id_source,
        "project-id": project_id,
        "project-id-source": project_id_source,
        "target": {
            "app-id": app_id,
            "app-name": "",
            "app-id-source": app_id_source,
            "project-id": project_id,
            "project-id-source": project_id_source,
            "base-url": base_url or None,
            "env-file": env_file or None,
        },
    }


def _write_report_file(path, payload):
    """Write a UTF-8 JSON deploy report to path and stamp report-file into payload."""
    report_path = Path(path).resolve()
    report_path.parent.mkdir(parents=True, exist_ok=True)
    payload["report-file"] = str(report_path)
    report_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="",
    )
    return report_path


def cmd_deploy(args):
    report_dest = getattr(args, "report", None) or ""
    log_lines: list[str] = []
    target_info = None
    # When --report is requested, progress lines go into the report log rather than stderr:
    # in Windows PowerShell 5.1, any stderr output under `2>&1 | Out-File` turns into a
    # NativeCommandError record even when the deploy succeeded.
    log_fn = log_lines.append if report_dest else _progress
    try:
        if args.require_clean:
            _ensure_clean_tree(args.project_dir)
        if args.dry_run:
            result = build_assembly(
                args.project_dir,
                output_dir=args.output,
                version=args.build_version or "",
                branch=args.branch,
                commit=args.commit,
            )
            payload = _build_result_dict(result)
            payload.update(_dry_run_target(args))
            if report_dest:
                _write_report_file(report_dest, payload)
            _emit(payload)
            return 0

        config = _config(args)
        client = make_client(config)
        app_id, app_id_source = _require_with_source(
            args.app_id, config.app_id, i18n.t("cli.require.app-id-flag")
        )
        project_id, project_id_source = _require_with_source(
            args.project_id, config.project_id, i18n.t("cli.require.project-id-flag")
        )
        target_info = {
            "app-id": app_id,
            "app-name": "",
            "app-id-source": app_id_source,
            "project-id": project_id,
            "project-id-source": project_id_source,
            "base-url": getattr(config, "base_url", "") or None,
            "env-file": args.env_file or None,
        }
        # The name is resolved inside the same wait as the deploy itself: a server that is still
        # starting refuses the listing behind the name just as it refuses the upload.
        with server_wait(client, args.server_start_timeout, log=log_fn):
            # An application is addressed by its id or by its exact name, the way apps
            # get/start/stop do: the name is what a person has in front of them, the id is what
            # the API wants. A UUID passes through without a request.
            app_id = client.resolve_app_id(app_id)
            target_info["app-id"] = app_id
            report = deploy_from_sources(
                client,
                app_id,
                project_id,
                project_dir=args.project_dir,
                output_dir=args.output,
                version=args.build_version or "",
                branch=args.branch,
                commit=args.commit,
                app_id_source=app_id_source,
                project_id_source=project_id_source,
                allow_data_loss=args.allow_data_loss,
                expected_app_name=args.expected_app_name or "",
                expected_app_uri=args.expected_app_uri or "",
                server_start_timeout=args.server_start_timeout,
                env_file=args.env_file or "",
                check_rollback_ready=bool(getattr(args, "check_rollback", False)),
                rollback_archive=getattr(args, "rollback_archive", None) or "",
                log=log_fn,
            )
        payload = report.to_dict()
        if report_dest:
            payload["log"] = list(log_lines)
            _write_report_file(report_dest, payload)
        _emit(payload)
        return 0 if report.ok else 1
    except (ApiError, ElemctlError, OSError) as error:
        if report_dest:
            failure_payload = {"ok": False, "log": list(log_lines), **_error_payload(error)}
            if target_info is not None:
                failure_payload["target"] = target_info
            try:
                _write_report_file(report_dest, failure_payload)
            except OSError:
                pass
        raise


def _user_list_id(client, args):
    """The id of the target user list: from the argument or from the application.

    Exactly one of the two is expected. --app takes the application's own list
    (default-user-list of its card) - that is the everyday case: the settings of
    the checklist are made on the list of a particular application, and its
    presentation is named after the application anyway.
    """
    target = getattr(args, "user_list", None)
    app = getattr(args, "app", None)
    if target and app:
        raise ElemctlError(i18n.t("cli.user-list-source-conflict"))
    if app:
        return client.app_user_list_id(app)
    if target:
        return client.resolve_user_list_id(target)
    raise ConfigError(i18n.t("cli.user-list-required"))


def cmd_user_lists_list(args):
    client = make_client(_config(args))
    _emit(client.list_user_lists(name=args.name or ""))
    return 0


def cmd_user_lists_get(args):
    client = make_client(_config(args))
    _emit(client.get_user_list(_user_list_id(client, args)))
    return 0


def cmd_user_lists_self_registration(args):
    """Self-registration of users of the list: read the state or change it."""
    client = make_client(_config(args))
    list_id = _user_list_id(client, args)
    if args.enable == args.disable:  # neither given, or both at once
        if args.enable:
            raise ElemctlError(i18n.t("cli.enable-disable-conflict"))
        _emit({"list-id": list_id, "self-registration": client.get_self_registration(list_id)})
        return 0
    settings = client.set_self_registration(list_id, enabled=args.enable)
    _emit({"list-id": list_id, "self-registration": settings})
    return 0



def _calculation_rules(args):
    """Read the rule fields from a file and apply the flags that were supplied."""
    rules = {}
    if getattr(args, "rules_file", ""):
        data = json.loads(Path(args.rules_file).read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ConfigError(i18n.t("cli.rules-file-not-object"))
        rules.update(data)
    for flag, key in (
        ("response_kind", "response-kind"),
        ("presentation_rule", "presentation-rule"),
        ("phone_rule", "phone-rule"),
        ("email_rule", "email-rule"),
    ):
        value = getattr(args, flag, "") or ""
        if value:
            rules[key] = value
    unknown = sorted(set(rules) - set(CALCULATION_RULE_FIELDS))
    if unknown:
        raise ConfigError(i18n.t(
            "cli.rules-unknown-keys",
            keys=", ".join(unknown), known=", ".join(CALCULATION_RULE_FIELDS),
        ))
    return rules


def cmd_user_lists_calculation_rules(args):
    """Show the account service's rules or update and verify the supplied fields."""
    client = make_client(_config(args))
    list_id = _user_list_id(client, args)
    service_type = args.service_type or OIDC_SERVICE
    rules = _calculation_rules(args)
    if not rules:
        service = client.find_account_service(
            list_id, service_id=args.service or "", service_type=service_type
        ) or {}
        result = {
            "list-id": list_id,
            "service-id": service.get("account-service-id"),
            "service-type": service.get("account-service-type"),
            "rules": service.get(CALCULATION_RULES_KEY),
        }
        if CALCULATION_RULES_KEY not in service:
            result["note"] = i18n.t("cli.rules-not-returned")
        _emit(result)
        return 0
    report = client.set_calculation_rules(
        list_id, rules, service_id=args.service or "", service_type=service_type
    )
    if not report.get("written"):
        raise ElemctlError(i18n.t("cli.rules-no-service", list=list_id, service=service_type))
    result = {"list-id": list_id, **report}
    verified = report.get("rules-verified") and report.get("other-fields-changed") == []
    if not verified:
        result.update(note=i18n.t("cli.rules-not-verified"), next=i18n.t("cli.rules-next"))
    _emit(result)
    return 0 if verified else 1


def cmd_user_lists_password_login(args):
    """Signing in with a login and a password - the account service of type Local.

    Without a flag the command answers with the current state; the answer says
    `enabled: null` when the list has no such service at all (nothing to sign in
    with by password), and `changed` tells whether this very call altered
    anything.
    """
    client = make_client(_config(args))
    list_id = _user_list_id(client, args)
    if args.enable == args.disable:
        if args.enable:
            raise ElemctlError(i18n.t("cli.enable-disable-conflict"))
        service = next(
            (
                item for item in client.list_account_services(list_id)
                if isinstance(item, dict)
                and str(item.get("account-service-type") or "").lower() == "local"
            ),
            None,
        )
        _emit({
            "list-id": list_id,
            "enabled": None if service is None else bool(service.get("enabled")),
            "changed": False,
        })
        return 0
    outcome = client.set_password_login(list_id, enabled=args.enable)
    service = outcome["service"]
    _emit({
        "list-id": list_id,
        "enabled": None if service is None else bool(service.get("enabled")),
        "changed": outcome["changed"],
    })
    return 0


def cmd_probe(args):
    """An isolated compilation check that does not touch the working application.

    The environment is taken WITHOUT ELEMENT_APP_ID and ELEMENT_PROJECT_ID: the
    probe must not be able to reach the working application, and the target
    project is chosen by the platform out of the Ид of the project descriptor.
    The exit code follows the compilation verdict; leftovers of a
    failed cleanup go to stderr, they do not change the verdict.

    --cleanup APP_ID is the other half of --keep: it removes a probe already left on
    the stand, starting from its application, and builds nothing. The flags of a run
    make no sense beside it and are refused rather than ignored. The key may be
    repeated: the probes are removed in turn (cleanup_probes), each with a report of its
    own, and a refusal of one does not stop the rest. One key answers the way it always did.
    """
    if args.cleanup:
        given = [
            flag for attribute, flag in _PROBE_RUN_OPTIONS
            if getattr(args, attribute, None) not in (None, "", False)
        ]
        if given:
            raise ElemctlError(i18n.t("probe.cleanup-flags", flags=", ".join(given)))
        client = make_client(_config(args))
        apps = repeated_values(args.cleanup)
        if len(apps) == 1:
            cleanup = cleanup_probe(client, apps[0], log=_progress)
            _emit(cleanup.to_dict())
            return 0 if cleanup.ok else 1
        answer = cleanup_probes(client, apps, log=_progress)
        _emit(answer)
        return 0 if answer["ok"] else 1
    if args.require_clean:
        _ensure_clean_tree(args.project_dir)
    config = _config(args)
    client = make_client(config)
    report = probe_project(
        client,
        project_dir=args.project_dir,
        output_dir=args.output,
        space_id=args.space_id or config.space_id or None,
        app_name=args.name or "",
        version=args.build_version or "",
        keep=args.keep,
        env_file=args.env_file,
        log=_progress,
    )
    _emit(report.to_dict())
    return 0 if report.ok else 1


#: The options of a probe run, which --cleanup does not take: dest, the spelling typed.
_PROBE_RUN_OPTIONS = (
    ("project_dir", "--project-dir"),
    ("output", "--output"),
    ("build_version", "--build-version"),
    ("name", "--name"),
    ("space_id", "--space-id"),
    ("keep", "--keep"),
    ("require_clean", "--require-clean"),
)


def cmd_branches_list(args):
    client = make_client(_config(args))
    _emit(client.list_branches(project_id=args.project_id or "", name=args.name or ""))
    return 0


def cmd_branches_get(args):
    client = make_client(_config(args))
    _emit(client.get_branch(args.branch_id))
    return 0


def cmd_branches_create(args):
    config = _config(args)
    client = make_client(config)
    project_id = _require(
        args.project_id, config.project_id, i18n.t("cli.require.project-id-flag")
    )
    _emit(client.create_branch(args.name, project_id, app_id=args.app_id or None))
    return 0


def cmd_branches_update(args):
    client = make_client(_config(args))
    _emit(client.update_branch(args.branch_id, app_id=args.app_id or None))
    return 0


def cmd_branches_delete(args):
    client = make_client(_config(args))
    response = client.delete_branch(args.branch_id)
    _emit(response if response is not None else {"deleted": True, "branch-id": args.branch_id})
    return 0


def cmd_branches_merge(args):
    client = make_client(_config(args))
    response = client.merge_branch(args.branch_id)
    _emit(response if response is not None else {"merged": True, "branch-id": args.branch_id})
    return 0


def cmd_dumps_create(args):
    config = _config(args)
    client = make_client(config)
    app_id = _require(args.app_id, config.app_id, i18n.t("cli.require.app-id-arg"))
    _emit(client.create_dump(app_id, description=args.description or ""))
    return 0


def cmd_dumps_get(args):
    client = make_client(_config(args))
    _emit(client.get_dump(args.app_id, args.dump_id))
    return 0


def cmd_tasks_list(args):
    client = make_client(_config(args))
    app_id = args.app_id or ""
    if app_id:
        resolver = getattr(client, "resolve_app_id", None)
        if callable(resolver):
            app_id = resolver(app_id)
    tasks = client.list_app_tasks(app_id)
    selected = select_app_tasks(
        tasks,
        since=getattr(args, "since", None) or "",
        limit=getattr(args, "limit", 0),
    )
    items = selected["items"]
    if getattr(args, "brief", False):
        items = [brief_task(item) for item in items]
    _emit(items)
    if getattr(args, "limit", 0) > 0 and selected["total"] > selected["shown"]:
        _progress(i18n.t("cli.tasks-list-truncated"))
    return 0


def cmd_tasks_get_group(args):
    client = make_client(_config(args))
    _emit(client.get_group_task(args.task_id))
    return 0


def cmd_tech_get(args):
    config = _config(args)
    client = make_client(config)
    app_id = _require(args.app_id, config.app_id, i18n.t("cli.require.app-id-arg"))
    _emit({"app-id": app_id, "technology-version": client.get_technology_version(app_id)})
    return 0


def cmd_tech_set(args):
    client = make_client(_config(args))
    _emit(client.set_technology_version(args.version, [args.app_id]))
    return 0


def cmd_debug_adapter(args):
    """The path to the platform debug adapter directory brought by the plugin.

    The directory holds a repo/ subdirectory with the jar files of the adapter - that is
    the ready value of the xbsl.debug.adapterPath setting for the VS Code extension. A
    missing plugin is an answer (found: false, code 0), not an error: a non-zero code
    would mean a failure.
    """
    path = plugins.debug_adapter_path()
    if path is None:
        _emit({"path": None, "found": False})
        return 0
    _emit({"path": str(path), "found": True, "adapter-class": plugins.ADAPTER_MAIN_CLASS})
    return 0


def cmd_plugins(args):
    """Plugin diagnostics: what the plugins bring - adapter directories and commands.

    The adapter directories are listed jar-less ones included (that is exactly
    what a diagnostic is for), the commands - with the entry point they arrived
    through and whether they are exposed to MCP. The failures name the plugins
    left out and the reason: a plugin that did not load, or a command that would
    have taken over a name of the core.
    """
    commands = getattr(args, "plugin_commands", None)
    failures = getattr(args, "plugin_failures", None)
    if commands is None or failures is None:
        commands, failures = plugins.discover_commands()
    paths = plugins.debug_adapter_paths()
    _emit(
        {
            "debug-adapter": [
                {"path": str(p), "has-jars": plugins.has_adapter_jars(p)} for p in paths
            ],
            "commands": [
                {
                    "name": command.name,
                    "source": command.source,
                    "mcp": command.tool_name if command.mcp else None,
                }
                for command in commands
            ],
            "failures": [failure.to_dict() for failure in failures],
        }
    )
    return 0


def cmd_self_update(args):
    """Update the installed elemctl by unpacking the wheel (safe while the exe is busy)."""
    from . import selfupdate

    old, new = selfupdate.self_update(
        version=args.version, log=_progress, stop=getattr(args, "stop_holders", None) or ""
    )
    _emit({"updated": old != new, "from": old, "to": new})
    return 0


def cmd_mcp(args):
    try:
        from . import mcp_server
    except ImportError:
        raise ElemctlError(i18n.t("cli.mcp-extra-required"))
    # A bad --env-file still fails right here, before the server starts - the same check
    # Config.from_env would raise on the first call, just not deferred to it: a typo in a
    # path given explicitly on this command line is worth knowing about immediately, not
    # minutes into a session. Other default-stand configuration problems (a bad
    # ELEMENT_TLS_VERIFY, credentials missing entirely) are NOT resolved here on purpose: not
    # _config(args), which used to build a whole Config up front and hand it to mcp_server as
    # a ready object - that pinned it for the life of the process, so the default stand's
    # .env, edited after the server started, was never re-read. Only the genuine overrides
    # (the flags actually given - base URL, client id and the rest) and --env-file, if any,
    # are passed instead; every call still without its own env_file rebuilds from the file on
    # an edit, the overrides applied on top each time.
    if args.env_file:
        ensure_env_file_exists(args.env_file)
    mcp_server.main(
        overrides={
            "base_url": args.base_url,
            "client_id": args.client_id,
            "client_secret": args.client_secret,
            "timeout": args.timeout,
        },
        env_file=args.env_file,
    )
    return 0


# -- parser --------------------------------------------------------------------


def _plugin_handler(command):
    """The CLI handler of a plugin command: the context, the call, the JSON, the exit code."""

    def handle(args):
        config = _config(args)
        context = plugins.CommandContext(
            config,
            client_factory=make_client,
            log=_progress,
            surface=plugins.SURFACE_CLI,
            env_file=args.env_file or "",
        )
        values = {argument.dest: _plugin_value(args, argument) for argument in command.arguments}
        result = command.handler(context, **values)
        _emit(result)
        # The "exit-code" field of the result when it holds a code, otherwise the convention
        # of the core reports: ok: false is exit code 1.
        return plugins.exit_code(result)

    return handle


def _plugin_value(args, argument):
    """The value of a plugin argument in the parse, or its declared default.

    A multiple option that was never given is None in the parse rather than its default, and
    a multiple positional one is not in the parse at all (see _argument_kwargs), so the default
    comes from the declaration, as a list of its own.
    """
    value = getattr(args, argument.dest, argument.value_default)
    if argument.multiple and value is None:
        return argument.value_default
    return value


def _with_note(text, key):
    """A help text followed by a note of the core, or the note alone when the text is empty."""
    return " ".join(part for part in (text, i18n.t(key)) if part)


class _PositionalChoices(tuple):
    """The choices of a multiple positional argument, which also admit its absence.

    Before Python 3.14 argparse checks the default of a nargs="*" positional against the
    choices when the command line gave it no value. That default is argparse.SUPPRESS, which no
    plugin lists, so an optional argument with choices refused its own absence with "invalid
    choice: '==SUPPRESS=='". Every value of the command line is still checked, and the help and
    the refusals list the declared choices alone: iterating the tuple yields nothing else.
    """

    def __contains__(self, value):
        return value is argparse.SUPPRESS or super().__contains__(value)


def _argument_kwargs(argument):
    """Translate an argument declaration into the keyword arguments of add_argument."""
    kwargs = {"help": argument.help}
    if argument.type is bool:
        kwargs["action"] = "store_true"
        return kwargs
    kwargs["type"] = argument.type
    kwargs["default"] = argument.default
    if argument.choices:
        kwargs["choices"] = list(argument.choices)
    if argument.multiple and not argument.is_option:
        # The values follow one another, and a required argument needs one at least. An absent
        # one stays out of the parse: argparse neither converts the SUPPRESS default of such a
        # positional nor calls its action with it, and _plugin_value falls back to the
        # declared default. (A "?" positional needs _MISSING instead, see below.)
        kwargs["nargs"] = "+" if argument.required else "*"
        kwargs["default"] = argparse.SUPPRESS
        if argument.choices:
            kwargs["choices"] = _PositionalChoices(argument.choices)
        kwargs["help"] = _with_note(argument.help, "cli.help.plugin-multiple-positional")
        return kwargs
    if argument.multiple:
        # Every occurrence is kept. The default stays out of the parser: argparse appends the
        # values of the command line to a default list instead of replacing it.
        kwargs["action"] = "append"
        kwargs["default"] = None
        kwargs["help"] = _with_note(argument.help, "cli.help.plugin-multiple")
    if argument.is_option:
        if argument.required:
            kwargs["required"] = True
    elif not argument.required:
        kwargs["nargs"] = "?"
    return kwargs


# The absent aliased positional. SUPPRESS would say the same thing, but argparse runs
# `type` over a string default before it looks for SUPPRESS, and SUPPRESS is a string:
# on Python 3.10 an int argument refused its own marker with "invalid int value:
# '==SUPPRESS=='". A plain object is converted by nothing.
_MISSING = object()


class _AliasedPositional(argparse.Action):
    """The positional half of an aliased argument: its absence must not clear the dest.

    argparse hands an optional positional its own default when the command line carried
    none, and that default would land on the dest the key form had just filled. Here the
    default is _MISSING, and seeing it means write nothing at all - the dest keeps what
    the key form put there, or stays out of the namespace when neither form was given.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        if values is _MISSING:
            if getattr(namespace, self.dest, None) is _MISSING:
                delattr(namespace, self.dest)
            return
        setattr(namespace, self.dest, values)


def _add_aliased_positional(parser, argument):
    """A positional plugin argument and its CLI-only key synonym (Argument.cli_alias).

    The MCP tool keeps the one parameter it always had (see mcp_server._plugin_tool) -
    the alias changes what THIS parser accepts, nothing about the declared arguments.
    A mutually exclusive group lets either form fill the same dest: both at once is a
    parser refusal ("not allowed with argument ..."), and required carries over to the
    group, so a required argument given by neither form refuses just the same.

    Neither half writes a default: an option left at its own implicit default of None
    would win the namespace the moment the parser builds it (the option is added second,
    and it is not the positional's nargs="?" default that argparse falls back to first) -
    silently overriding a non-None default the plugin declared. With both halves quiet the
    dest stays out of the namespace whenever neither form is given, and _plugin_handler
    already falls back to Argument.value_default for exactly that case, the same way it
    does for every other argument.

    A multiple argument keeps the pair and the dest. The positional half takes any number
    of values (nargs="*", whether one is needed is the group's to say), and the key may be
    repeated (action="append"), so "--page 1 --page 2" hands over both values rather than
    the last one. Both halves stay quiet through argparse.SUPPRESS here (see
    _argument_kwargs). The _MISSING of a single argument would not do: argparse puts a
    default into the namespace before it parses, and the append would then start from the
    marker instead of an empty list and fail on it.
    """
    group = parser.add_mutually_exclusive_group(required=argument.required)
    kwargs = _argument_kwargs(argument)
    kwargs.pop("required", None)
    alias = {
        "dest": argument.dest, "type": argument.type, "default": argparse.SUPPRESS,
        "choices": list(argument.choices) or None,
        "help": i18n.t("cli.help.plugin-alias", name=argument.name),
    }
    if argument.multiple:
        kwargs["nargs"] = "*"
        alias.update(action="append", help=_with_note(alias["help"], "cli.help.plugin-multiple"))
    else:
        kwargs.update(nargs="?", default=_MISSING, action=_AliasedPositional)
    group.add_argument(argument.name, **kwargs)
    group.add_argument(argument.cli_alias, **alias)


def add_plugin_commands(sub, discover=None):
    """Register the commands the plugins bring as subcommands; return (registered, failures).

    A name that the core already occupies is not taken over: a plugin must not be
    able to substitute itself for `deploy`. The check is against the parsers
    already registered, so it stays true whatever the core grows.

    Neither a clash nor a plugin that did not load is fatal any more. Both used to
    stop the parser from being built, and one broken plugin took every command
    down, the core ones included. Now such a command is left out and returned
    among the failures (plugins.PluginFailure), which main names on stderr.

    discover stands in for plugins.discover_commands: plugin_namespace registers a
    stand-in command through it to see what the CLI keeps beside a plugin command.
    """
    registered = []
    commands, failures = (discover or plugins.discover_commands)()
    for command in commands:
        if command.name in sub.choices:
            failures.append(plugins.PluginFailure(command.source, PluginError(i18n.t(
                "plugins.command-name-taken", where=command.source, name=command.name
            ))))
            continue
        parser = sub.add_parser(command.name, help=command.help)
        for argument in command.arguments:
            if argument.cli_alias:
                _add_aliased_positional(parser, argument)
            elif argument.cli_prefix_alias:
                parser.add_argument(
                    argument.name, argument.cli_prefix_alias, **_argument_kwargs(argument)
                )
            else:
                parser.add_argument(argument.name, **_argument_kwargs(argument))
        parser.set_defaults(handler=_plugin_handler(command), plugin_command=command)
        registered.append(command)
    return registered, failures


#: The stand-in command plugin_namespace registers in place of the plugins.
_NAMESPACE_PROBE = "elemctl-namespace-probe"


@functools.lru_cache(maxsize=None)
def plugin_namespace():
    """What the parse of a plugin command holds before its own arguments: (names, options).

    names are the value names the CLI itself keeps in the namespace a plugin command is
    parsed into: the options and the command word of the root, the handler main calls and
    the bookkeeping of the plugins that set_defaults puts beside them. options are the option
    strings the subparser of a command answers itself, -h and --help. A plugin argument that
    takes one of the names overwrites the value of the CLI or is overwritten by it: a
    positional `handler` replaced the function main calls with a string, and the call ended
    in a TypeError. An option that takes one of the option strings stopped the parser of the
    whole CLI from being built, every command of the core included, with a bare
    argparse.ArgumentError. So plugins.Command.validate refuses both, and it reads them off a
    parser built the way main builds it, with a stand-in command in place of the plugins: a
    list copied by hand would miss the next name the core starts to keep.

    Cached: the names depend on the code alone, not on the language or the environment.
    """
    probe = plugins.Command(name=_NAMESPACE_PROBE, help="", handler=lambda context: None)
    parser = build_parser(discover=lambda: ([probe], []))
    command = _choices_of(parser, "command")[_NAMESPACE_PROBE]
    names = set(parser._defaults) | set(command._defaults)
    for action in parser._actions + command._actions:
        # -h, --help and --version exit instead of storing a value: their default is SUPPRESS.
        if action.dest != argparse.SUPPRESS and action.default is not argparse.SUPPRESS:
            names.add(action.dest)
    return frozenset(names), tuple(command._option_string_actions)


def _add_app_ref(p, *, required=False):
    """Declare the application reference in BOTH forms - positionally and as `--app-id`.

    The two halves of the toolkit disagreed on the form: `deploy` and `apps ensure` take the
    option, the `apps` commands took the positional only, and a call written the other way
    answered with a usage error rather than doing the work. Both are accepted now; a required
    reference stays required, but the complaint comes from the handler, which knows about the
    environment default, instead of from argparse, which does not.
    """
    p.add_argument(
        "app_id", nargs="?", metavar="APP_ID",
        help=i18n.t("cli.help.arg.app-ref-required" if required else "cli.help.arg.app-ref"),
    )
    p.add_argument(
        "--app-id", dest="app_id_option", metavar="APP_ID",
        help=i18n.t("cli.help.arg.app-ref-option"),
    )


def _app_ref(args):
    """The reference given either way; two DIFFERENT values are a mistake worth naming."""
    positional = getattr(args, "app_id", None)
    option = getattr(args, "app_id_option", None)
    if positional and option and positional != option:
        raise ConfigError(i18n.t("cli.app-ref-twice", positional=positional, option=option))
    return positional or option


def _add_create_flags(p):
    """Add the application source and creation flags (shared by apps create and apps ensure)."""
    p.add_argument("name", metavar="NAME", help=i18n.t("cli.help.arg.app-name"))
    p.add_argument("--project-id", help=i18n.t("cli.help.create-project-id"))
    p.add_argument("--version-id", help=i18n.t("cli.help.create-version-id"))
    p.add_argument("--latest-build", action="store_true", help=i18n.t("cli.help.create-latest-build"))
    p.add_argument("--space-id", help=i18n.t("cli.help.create-space-id"))
    p.add_argument("--tech-version", help=i18n.t("cli.help.create-tech-version"))
    p.add_argument("--no-dev-mode", action="store_true", help=i18n.t("cli.help.create-no-dev-mode"))
    p.add_argument("--wait", action="store_true", help=i18n.t("cli.help.create-wait"))
    p.add_argument("--verify", action="store_true", help=i18n.t("cli.help.create-verify"))
    p.add_argument(
        "--no-verify", action="store_true", help=i18n.t("cli.help.create-no-verify")
    )


# The global options are declared on the root parser, so argparse only accepts them
# BEFORE the subcommand: "elemctl deploy --env-file .env" used to die with
# "unrecognized arguments". They are hoisted to the front of argv instead, which keeps
# the order rule out of the checklists and out of the skills. plugins.Command.validate
# reads this list and _GLOBAL_FLAGS below, and refuses a plugin argument of the same name.
_GLOBAL_OPTIONS = (
    "--base-url",
    "--client-id",
    "--client-secret",
    "--env-file",
    "--timeout",
    "--lang",
)

# The same, for the global options that take no value: they are hoisted as a single token.
# --quiet is here for the same reason --json is: a plugin command with --quiet after it, the
# way the plugin's own command line accepts the key, used to be refused as an unrecognized
# argument before it did any work.
_GLOBAL_FLAGS = ("--json", "--quiet")


def _hoist_global_options(argv):
    """Move the global options standing after the subcommand to the front of argv.

    Both spellings are handled ("--env-file path" and "--env-file=path"). Everything
    after a bare "--" is left untouched: there the tokens belong to the command, not
    to the parser. An option without a value is left in place as well - let argparse
    report it in its own words.
    """
    argv = list(argv)
    hoisted, rest = [], []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            rest.extend(argv[index:])
            break
        if arg in _GLOBAL_FLAGS:
            hoisted.append(arg)
            index += 1
            continue
        if arg in _GLOBAL_OPTIONS and index + 1 < len(argv):
            hoisted.extend([arg, argv[index + 1]])
            index += 2
            continue
        if any(arg.startswith(option + "=") for option in _GLOBAL_OPTIONS):
            hoisted.append(arg)
            index += 1
            continue
        rest.append(arg)
        index += 1
    return hoisted + rest


def _move_plugin_prefix_aliases(argv, commands):
    """Move leading aliases after the command that declares them."""
    command_aliases = {
        command.name: {arg.cli_prefix_alias for arg in command.arguments if arg.cli_prefix_alias}
        for command in commands
    }
    known = set().union(*command_aliases.values())
    if not known:
        return argv

    # The global options already precede any command-specific arguments.
    first = 0
    while first < len(argv):
        flag, equals, _ = argv[first].partition("=")
        if flag in _GLOBAL_OPTIONS:
            first += 1 if equals else 2
        elif flag in _GLOBAL_FLAGS:
            first += 1
        else:
            break

    index = first
    aliases = set()
    while index < len(argv):
        flag, equals, _ = argv[index].partition("=")
        if flag not in known:
            break
        aliases.add(flag)
        index += 1
        if not equals:
            if index == len(argv) or argv[index] == "--":
                return argv
            index += 1

    if aliases and index < len(argv) and aliases <= command_aliases.get(argv[index], set()):
        return argv[:first] + [argv[index]] + argv[first:index] + argv[index + 1:]
    return argv


def _requested_command(argv):
    """The subcommand a call names: the first word after the global options ("" for none).

    The global options stand at the front by now (_hoist_global_options), and every one
    of them but the flags takes a value.
    """
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            return ""
        if token in _GLOBAL_OPTIONS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token
    return ""


def _missing_plugin_command(parser, argv, failures):
    """The refusal of a command that is missing while plugins failed to load, or None."""
    if not failures:
        return None
    requested = _requested_command(argv)
    if not requested or requested in _choices_of(parser, "command"):
        return None
    return {
        "error": i18n.t(
            "cli.plugin-command-unavailable",
            command=requested,
            sources=", ".join(failure.source for failure in failures),
        ),
        "plugin-failures": [failure.to_dict() for failure in failures],
    }


def _choices_of(parser, dest):
    """The named subcommands of a parser: {name: parser} ({} when it has none).

    The commands of the root are declared with dest="command", the actions of a
    group with dest="subcommand" - that is what tells a group from a plain command
    with a positional argument of its own.
    """
    for item in getattr(parser, "_actions", []):
        if getattr(item, "dest", "") == dest and getattr(item, "choices", None):
            return dict(item.choices)
    return {}


def _action_first_hint(parser, argv):
    """The hint for "elemctl <group> --flag": the action comes first, its flags after it.

    argparse answers such a call with "invalid choice: '<value>'" naming the VALUE of
    the flag - and the reader starts looking for the mistake in the value, while the
    missing word is the action. The trap is not hypothetical: documents and agents
    write `tasks --app-id ...`, and the flag belongs to `tasks list`. Returns "" when
    the call is not of that shape.
    """
    commands = _choices_of(parser, "command")
    for index, token in enumerate(argv):
        if token in commands:
            actions = list(_choices_of(commands[token], "subcommand"))
            following = argv[index + 1] if index + 1 < len(argv) else ""
            if token == "apps" and following == "tasks":
                return i18n.t("cli.apps-tasks-hint")
            if not actions or not following.startswith("-"):
                return ""
            if following in ("-h", "--help"):
                return ""
            return i18n.t(
                "cli.action-first",
                group=token, first=actions[0], actions=", ".join(actions),
            )
        if not token.startswith("-"):
            return ""
    return ""


#: Where a parse keeps the values its keys of one value have got so far. No key can fill a
#: name with a colon in it, so the record never meets a value of a command, and _Parser takes
#: it out of the namespace before the parse is handed over.
_GIVEN = "elemctl:given"


def _shown(value):
    """A value as a refusal names it: the values of a key with nargs are joined by spaces."""
    if isinstance(value, (list, tuple)):
        return " ".join(str(item) for item in value)
    return str(value)


class _OneValue(argparse._StoreAction):
    """The store action of a key of one value: a repetition with a different value is refused.

    argparse keeps the last value of a key given twice and drops the earlier one without a
    word. `--output a --output b` wrote to b, and nothing said that a had been ignored. Here
    the value of a repetition is compared with the one the key already got in this parse. The
    same value passes, since a script that assembles a command line out of parts may well
    repeat a key. A different one is a refusal of the parser with exit code 2, like any other,
    and it names the key and both values before the command runs.

    The values compared are the converted ones, which the command would get, so `--limit 5`
    and `--limit 05` agree. A positional argument is left alone: argparse hands it its values
    once. The keys that collect several values (action="append") and the flags (store_true,
    store_false, count) have actions of their own and never get here.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        if self.option_strings:
            given = vars(namespace).setdefault(_GIVEN, {})
            if self in given and given[self] != values:
                raise argparse.ArgumentError(None, i18n.t(
                    "cli.key-repeated", key="/".join(self.option_strings),
                    first=_shown(given[self]), second=_shown(values),
                ))
            given[self] = values
        super().__call__(parser, namespace, values, option_string)


class _Parser(i18n.ArgumentParser):
    """The parser of the CLI and of every command in it, the commands of the plugins included.

    A key declared without an action of its own is built as _OneValue, which the class
    registers in place of the plain store action. The commands are parsers of this class as
    well: add_subparsers builds them with the class of their parent, and a plugin command
    declares its keys through the same add_argument. So the common flags, the keys of the core
    and the keys of the plugins fall under one rule, stated in one place.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.register("action", None, _OneValue)
        self.register("action", "store", _OneValue)

    def parse_known_args(self, args=None, namespace=None):
        # A command is parsed into a namespace of its own and then copied into the one of
        # the root, so its record is taken out here, before the copy.
        namespace, extras = super().parse_known_args(args, namespace)
        vars(namespace).pop(_GIVEN, None)
        return namespace, extras


def build_parser(discover=None):
    parser = _Parser(
        prog="elemctl",
        description=i18n.t("cli.help.description"),
    )
    parser.add_argument("--base-url", help=i18n.t("cli.help.base-url"))
    parser.add_argument("--client-id", help=i18n.t("cli.help.client-id"))
    parser.add_argument("--client-secret", help=i18n.t("cli.help.client-secret"))
    parser.add_argument("--env-file", help=i18n.t("cli.help.env-file"))
    parser.add_argument("--timeout", type=float, default=None, help=i18n.t("cli.help.timeout"))
    parser.add_argument(
        "--lang",
        choices=i18n.LANGS,
        help=i18n.t("cli.help.lang"),
    )
    parser.add_argument("--json", action="store_true", help=i18n.t("cli.help.json"))
    parser.add_argument("--quiet", action="store_true", help=i18n.t("cli.help.quiet"))
    parser.add_argument("--version", action="version", help=i18n.t("cli.help.version"),
                        version=f"elemctl {__version__}")

    # title= renders the list under a "commands:" heading instead of argparse's default
    # "positional arguments: command" - the same heading the sibling tools use.
    sub = parser.add_subparsers(
        dest="command",
        metavar=i18n.t("cli.help.command-metavar"),
        title=i18n.t("cli.help.commands-title"),
    )
    action = i18n.t("cli.help.action-metavar")  # the metavar for every group's subcommands

    p = sub.add_parser("token", help=i18n.t("cli.help.token"))
    p.set_defaults(handler=cmd_token)

    # apps ----------------------------------------------------------------
    apps = sub.add_parser(
        "apps", help=i18n.t("cli.help.apps"), description=i18n.t("cli.help.apps-description")
    )
    apps_sub = apps.add_subparsers(dest="subcommand", metavar=action, required=True)

    p = apps_sub.add_parser("list", help=i18n.t("cli.help.apps-list"))
    p.add_argument("--name", help=i18n.t("cli.help.apps-list-name"))
    # Repeatable: the help says several statuses are welcome, and a second --status used to
    # replace the first without a word.
    p.add_argument("--status", action="append", help=i18n.t("cli.help.apps-list-status"))
    p.add_argument(
        "--include-deleted",
        action="store_true",
        help=i18n.t("cli.help.apps-list-include-deleted"),
    )
    p.add_argument("--brief", action="store_true", help=i18n.t("cli.help.apps-list-brief"))
    p.set_defaults(handler=cmd_apps_list)

    p = apps_sub.add_parser("get", help=i18n.t("cli.help.apps-get"))
    _add_app_ref(p)
    p.set_defaults(handler=cmd_apps_get)

    p = apps_sub.add_parser("find", help=i18n.t("cli.help.apps-find"))
    p.add_argument("name", metavar="NAME", help=i18n.t("cli.help.arg.app-name"))
    p.add_argument(
        "--include-deleted",
        action="store_true",
        help=i18n.t("cli.help.apps-find-include-deleted"),
    )
    p.set_defaults(handler=cmd_apps_find)

    p = apps_sub.add_parser("create", help=i18n.t("cli.help.apps-create"))
    _add_create_flags(p)
    p.set_defaults(handler=cmd_apps_create)

    p = apps_sub.add_parser("ensure", help=i18n.t("cli.help.apps-ensure"))
    _add_create_flags(p)
    p.add_argument("--apply", action="store_true", help=i18n.t("cli.help.apps-ensure-apply"))
    p.set_defaults(handler=cmd_apps_ensure)

    p = apps_sub.add_parser("apply", help=i18n.t("cli.help.apps-apply"))
    _add_app_ref(p)
    p.add_argument(
        "version_id", metavar="VERSION_ID", help=i18n.t("cli.help.arg.version-id-required")
    )
    p.add_argument(
        "--check-rollback",
        action="store_true",
        help=i18n.t("cli.help.apps-apply-check-rollback"),
    )
    p.add_argument(
        "--rollback-archive",
        metavar="FILE",
        help=i18n.t("cli.help.apps-apply-rollback-archive"),
    )
    p.add_argument(
        "--restore-archive",
        metavar="FILE",
        help=i18n.t("cli.help.apps-apply-restore-archive"),
    )
    p.add_argument(
        "--project-id",
        help=i18n.t("cli.help.apps-apply-project-id"),
    )
    p.add_argument(
        "--expected-commit",
        help=i18n.t("cli.help.apps-apply-expected-commit"),
    )
    p.set_defaults(handler=cmd_apps_apply)

    p = apps_sub.add_parser("delete", help=i18n.t("cli.help.apps-delete"))
    _add_app_ref(p, required=True)
    p.set_defaults(handler=cmd_apps_delete)

    p = apps_sub.add_parser("start", help=i18n.t("cli.help.apps-start"))
    _add_app_ref(p)
    p.set_defaults(handler=cmd_apps_start)

    p = apps_sub.add_parser("stop", help=i18n.t("cli.help.apps-stop"))
    _add_app_ref(p)
    p.set_defaults(handler=cmd_apps_stop)

    p = apps_sub.add_parser("convert", help=i18n.t("cli.help.apps-convert"))
    _add_app_ref(p)
    p.add_argument("--wait", action="store_true", help=i18n.t("cli.help.apps-convert-wait"))
    p.set_defaults(handler=cmd_apps_convert)

    p = apps_sub.add_parser("debug", help=i18n.t("cli.help.apps-debug"))
    _add_app_ref(p)
    p.set_defaults(handler=cmd_apps_debug)

    p = apps_sub.add_parser("users", help=i18n.t("cli.help.apps-users"))
    _add_app_ref(p)
    p.set_defaults(handler=cmd_apps_users)

    p = apps_sub.add_parser("token-access", help=i18n.t("cli.help.apps-token-access"))
    _add_app_ref(p, required=True)
    # Repeatable: a second --user used to replace the first without a word.
    p.add_argument("--user", action="append", help=i18n.t("cli.help.apps-token-access-user"))
    p.add_argument("--enable", action="store_true", help=i18n.t("cli.help.apps-token-access-enable"))
    p.add_argument("--disable", action="store_true", help=i18n.t("cli.help.apps-token-access-disable"))
    p.set_defaults(handler=cmd_apps_token_access)

    p = apps_sub.add_parser("export", help=i18n.t("cli.help.apps-export"))
    _add_app_ref(p)
    p.add_argument("--output", help=i18n.t("cli.help.apps-export-output"))
    p.set_defaults(handler=cmd_apps_export)

    p = apps_sub.add_parser(
        "export-extension", help=i18n.t("cli.help.apps-export-extension")
    )
    _add_app_ref(p)
    p.add_argument("extension", metavar="EXTENSION", help=i18n.t("cli.help.arg.extension"))
    p.add_argument("--output", help=i18n.t("cli.help.apps-export-extension-output"))
    p.set_defaults(handler=cmd_apps_export_extension)

    # spaces ----------------------------------------------------------------
    spaces = sub.add_parser("spaces", help=i18n.t("cli.help.spaces"))
    spaces_sub = spaces.add_subparsers(dest="subcommand", metavar=action, required=True)
    p = spaces_sub.add_parser("list", help=i18n.t("cli.help.spaces-list"))
    p.set_defaults(handler=cmd_spaces_list)

    # projects --------------------------------------------------------------
    projects = sub.add_parser("projects", help=i18n.t("cli.help.projects"))
    projects_sub = projects.add_subparsers(dest="subcommand", metavar=action, required=True)

    p = projects_sub.add_parser("list", help=i18n.t("cli.help.projects-list"))
    p.add_argument("--name", help=i18n.t("cli.help.projects-list-name"))
    p.add_argument(
        "--include-deleted",
        action="store_true",
        help=i18n.t("cli.help.projects-list-include-deleted"),
    )
    p.set_defaults(handler=cmd_projects_list)

    p = projects_sub.add_parser("get", help=i18n.t("cli.help.projects-get"))
    p.add_argument("project_id", nargs="?", metavar="PROJECT_ID", help=i18n.t("cli.help.arg.project-id"))
    p.set_defaults(handler=cmd_projects_get)

    p = projects_sub.add_parser("delete", help=i18n.t("cli.help.projects-delete"))
    p.add_argument("project_id", metavar="PROJECT_ID", help=i18n.t("cli.help.arg.project-id-required"))
    p.set_defaults(handler=cmd_projects_delete)

    # builds ----------------------------------------------------------------
    builds = sub.add_parser("builds", help=i18n.t("cli.help.builds"))
    builds_sub = builds.add_subparsers(dest="subcommand", metavar=action, required=True)

    p = builds_sub.add_parser("list", help=i18n.t("cli.help.builds-list"))
    p.add_argument("--project-id", help=i18n.t("cli.help.arg.project-id"))
    p.add_argument(
        "--limit", type=int, default=10, help=i18n.t("cli.help.builds-list-limit")
    )
    p.add_argument(
        "--brief", action="store_true", help=i18n.t("cli.help.builds-list-brief")
    )
    p.set_defaults(handler=cmd_builds_list)

    p = builds_sub.add_parser("get", help=i18n.t("cli.help.builds-get"))
    p.add_argument("version", metavar="VERSION", help=i18n.t("cli.help.arg.assembly-version"))
    p.add_argument("--project-id", help=i18n.t("cli.help.arg.project-id"))
    p.set_defaults(handler=cmd_builds_get)

    p = builds_sub.add_parser("upload", help=i18n.t("cli.help.builds-upload"))
    p.add_argument("file", metavar="FILE", help=i18n.t("cli.help.arg.assembly-file"))
    p.add_argument("--project-id", help=i18n.t("cli.help.builds-upload-project-id"))
    p.add_argument(
        "--new-project",
        action="store_true",
        help=i18n.t("cli.help.builds-upload-new-project"),
    )
    p.add_argument(
        "--force-rename",
        action="store_true",
        help=i18n.t("cli.help.builds-upload-force-rename"),
    )
    p.add_argument("--space-id", help=i18n.t("cli.help.arg.space-id"))
    p.set_defaults(handler=cmd_builds_upload)

    p = builds_sub.add_parser("delete", help=i18n.t("cli.help.builds-delete"))
    p.add_argument("version", metavar="VERSION", help=i18n.t("cli.help.arg.assembly-version"))
    p.add_argument("--project-id", help=i18n.t("cli.help.arg.project-id"))
    p.set_defaults(handler=cmd_builds_delete)

    # build -----------------------------------------------------------------
    p = sub.add_parser("build", help=i18n.t("cli.help.build"))
    p.add_argument("--project-dir", help=i18n.t("cli.help.build-project-dir"))
    p.add_argument("--output", help=i18n.t("cli.help.build-output"))
    p.add_argument("--build-version", help=i18n.t("cli.help.build-build-version"))
    p.add_argument("--last-build", help=i18n.t("cli.help.build-last-build"))
    p.add_argument("--commit", help=i18n.t("cli.help.build-commit"))
    p.add_argument("--branch", help=i18n.t("cli.help.build-branch"))
    p.add_argument(
        "--kind",
        choices=["application", "library", "extension"],
        help=i18n.t("cli.help.build-kind"),
    )
    p.add_argument(
        "--require-clean",
        action="store_true",
        help=i18n.t("cli.help.build-require-clean"),
    )
    p.set_defaults(handler=cmd_build)

    # inspect ---------------------------------------------------------------
    p = sub.add_parser("inspect", help=i18n.t("cli.help.inspect"))
    p.add_argument("file", metavar="FILE", help=i18n.t("cli.help.inspect-file"))
    p.set_defaults(handler=cmd_inspect)

    # deploy ----------------------------------------------------------------
    p = sub.add_parser("deploy", help=i18n.t("cli.help.deploy"))
    p.add_argument("--expected-app-name", help=i18n.t("cli.help.deploy-expected-app-name"))
    p.add_argument("--expected-app-uri", help=i18n.t("cli.help.deploy-expected-app-uri"))
    p.add_argument("--app-id", help=i18n.t("cli.help.arg.app-id"))
    p.add_argument("--project-id", help=i18n.t("cli.help.arg.project-id"))
    p.add_argument("--project-dir", help=i18n.t("cli.help.deploy-project-dir"))
    p.add_argument("--output", help=i18n.t("cli.help.deploy-output"))
    p.add_argument("--build-version", help=i18n.t("cli.help.deploy-build-version"))
    p.add_argument("--branch", help=i18n.t("cli.help.deploy-branch"))
    p.add_argument("--commit", help=i18n.t("cli.help.deploy-commit"))
    p.add_argument("--dry-run", action="store_true", help=i18n.t("cli.help.deploy-dry-run"))
    p.add_argument(
        "--require-clean",
        action="store_true",
        help=i18n.t("cli.help.deploy-require-clean"),
    )
    p.add_argument(
        "--allow-data-loss",
        action="store_true",
        help=i18n.t("cli.help.deploy-allow-data-loss"),
    )
    p.add_argument(
        "--server-start-timeout",
        type=float,
        default=SERVER_START_TIMEOUT,
        help=i18n.t("cli.help.deploy-server-start-timeout"),
    )
    p.add_argument(
        "--report",
        metavar="FILE",
        help=i18n.t("cli.help.deploy-report"),
    )
    p.add_argument(
        "--check-rollback",
        action="store_true",
        help=i18n.t("cli.help.deploy-check-rollback"),
    )
    p.add_argument(
        "--rollback-archive",
        metavar="FILE",
        help=i18n.t("cli.help.deploy-rollback-archive"),
    )
    p.set_defaults(handler=cmd_deploy)

    # user-lists ------------------------------------------------------------
    user_lists = sub.add_parser("user-lists", help=i18n.t("cli.help.user-lists"))
    user_lists_sub = user_lists.add_subparsers(dest="subcommand", metavar=action, required=True)

    def add_target(parser):
        """The target list: a positional argument or --app (the application's own list)."""
        parser.add_argument(
            "user_list", nargs="?", metavar="LIST", help=i18n.t("cli.help.arg.user-list")
        )
        parser.add_argument("--app", help=i18n.t("cli.help.user-lists-app"))

    p = user_lists_sub.add_parser("list", help=i18n.t("cli.help.user-lists-list"))
    p.add_argument("--name", help=i18n.t("cli.help.user-lists-list-name"))
    p.set_defaults(handler=cmd_user_lists_list)

    p = user_lists_sub.add_parser("get", help=i18n.t("cli.help.user-lists-get"))
    add_target(p)
    p.set_defaults(handler=cmd_user_lists_get)

    p = user_lists_sub.add_parser(
        "self-registration", help=i18n.t("cli.help.user-lists-self-registration")
    )
    add_target(p)
    p.add_argument("--enable", action="store_true", help=i18n.t("cli.help.user-lists-enable"))
    p.add_argument("--disable", action="store_true", help=i18n.t("cli.help.user-lists-disable"))
    p.set_defaults(handler=cmd_user_lists_self_registration)

    p = user_lists_sub.add_parser(
        "password-login", help=i18n.t("cli.help.user-lists-password-login")
    )
    add_target(p)
    p.add_argument("--enable", action="store_true", help=i18n.t("cli.help.user-lists-enable"))
    p.add_argument("--disable", action="store_true", help=i18n.t("cli.help.user-lists-disable"))
    p.set_defaults(handler=cmd_user_lists_password_login)

    p = user_lists_sub.add_parser(
        "calculation-rules", help=i18n.t("cli.help.user-lists-calculation-rules")
    )
    add_target(p)
    p.add_argument("--rules-file", help=i18n.t("cli.help.rules-file"))
    p.add_argument("--response-kind", help=i18n.t("cli.help.rule-response-kind"))
    p.add_argument("--presentation-rule", help=i18n.t("cli.help.rule-presentation"))
    p.add_argument("--phone-rule", help=i18n.t("cli.help.rule-phone"))
    p.add_argument("--email-rule", help=i18n.t("cli.help.rule-email"))
    p.add_argument("--service", help=i18n.t("cli.help.rules-service"))
    p.add_argument("--service-type", help=i18n.t("cli.help.rules-service-type"))
    p.set_defaults(handler=cmd_user_lists_calculation_rules)

    # probe -----------------------------------------------------------------
    p = sub.add_parser("probe", help=i18n.t("cli.help.probe"))
    p.add_argument("--project-dir", help=i18n.t("cli.help.probe-project-dir"))
    p.add_argument("--output", help=i18n.t("cli.help.probe-output"))
    p.add_argument("--build-version", help=i18n.t("cli.help.probe-build-version"))
    p.add_argument("--name", help=i18n.t("cli.help.probe-name"))
    p.add_argument("--space-id", help=i18n.t("cli.help.probe-space-id"))
    p.add_argument("--keep", action="store_true", help=i18n.t("cli.help.probe-keep"))
    p.add_argument(
        "--require-clean",
        action="store_true",
        help=i18n.t("cli.help.probe-require-clean"),
    )
    # Repeatable: a second --cleanup used to replace the first without a word.
    p.add_argument(
        "--cleanup", metavar="APP_ID", action="append", help=i18n.t("cli.help.probe-cleanup")
    )
    p.set_defaults(handler=cmd_probe)

    # verify-deploy -------------------------------------------------------
    p = sub.add_parser("verify-deploy", help=i18n.t("cli.help.verify-deploy"))
    _add_app_ref(p)
    p.add_argument("--version-id", help=i18n.t("cli.help.verify-version-id"))
    p.add_argument("--expected-version", help=i18n.t("cli.help.verify-expected-version"))
    p.add_argument("--since-minutes", type=int, default=30,
                   help=i18n.t("cli.help.verify-since-minutes"))
    p.set_defaults(handler=cmd_verify_deploy)

    # branches ----------------------------------------------------------------
    branches = sub.add_parser("branches", help=i18n.t("cli.help.branches"))
    branches_sub = branches.add_subparsers(dest="subcommand", metavar=action, required=True)

    p = branches_sub.add_parser("list", help=i18n.t("cli.help.branches-list"))
    p.add_argument("--project-id", help=i18n.t("cli.help.arg.project-id"))
    p.add_argument("--name", help=i18n.t("cli.help.branches-list-name"))
    p.set_defaults(handler=cmd_branches_list)

    p = branches_sub.add_parser("get", help=i18n.t("cli.help.branches-get"))
    p.add_argument("branch_id", metavar="ID", help=i18n.t("cli.help.arg.branch-id"))
    p.set_defaults(handler=cmd_branches_get)

    p = branches_sub.add_parser("create", help=i18n.t("cli.help.branches-create"))
    p.add_argument("name", metavar="NAME", help=i18n.t("cli.help.arg.branch-name"))
    p.add_argument("--project-id", help=i18n.t("cli.help.arg.project-id"))
    p.add_argument("--app-id", help=i18n.t("cli.help.branches-create-app-id"))
    p.set_defaults(handler=cmd_branches_create)

    p = branches_sub.add_parser("update", help=i18n.t("cli.help.branches-update"))
    p.add_argument("branch_id", metavar="ID", help=i18n.t("cli.help.arg.branch-id"))
    p.add_argument("--app-id", help=i18n.t("cli.help.arg.app-id"))
    p.set_defaults(handler=cmd_branches_update)

    p = branches_sub.add_parser("delete", help=i18n.t("cli.help.branches-delete"))
    p.add_argument("branch_id", metavar="ID", help=i18n.t("cli.help.arg.branch-id"))
    p.set_defaults(handler=cmd_branches_delete)

    p = branches_sub.add_parser("merge", help=i18n.t("cli.help.branches-merge"))
    p.add_argument("branch_id", metavar="ID", help=i18n.t("cli.help.arg.branch-id"))
    p.set_defaults(handler=cmd_branches_merge)

    # dumps ----------------------------------------------------------------
    dumps = sub.add_parser("dumps", help=i18n.t("cli.help.dumps"))
    dumps_sub = dumps.add_subparsers(dest="subcommand", metavar=action, required=True)

    p = dumps_sub.add_parser("create", help=i18n.t("cli.help.dumps-create"))
    p.add_argument("app_id", nargs="?", metavar="APP_ID", help=i18n.t("cli.help.arg.app-id"))
    p.add_argument("--description", help=i18n.t("cli.help.dumps-create-description"))
    p.set_defaults(handler=cmd_dumps_create)

    p = dumps_sub.add_parser("get", help=i18n.t("cli.help.dumps-get"))
    p.add_argument("app_id", metavar="APP_ID", help=i18n.t("cli.help.arg.app-id-required"))
    p.add_argument("dump_id", metavar="DUMP_ID", help=i18n.t("cli.help.arg.dump-id"))
    p.set_defaults(handler=cmd_dumps_get)

    # tasks ----------------------------------------------------------------
    # The description spells the forms out: the group is asked for by documents and by
    # agents as "tasks --app-id ...", and the flag belongs to the action, not to the group.
    tasks = sub.add_parser(
        "tasks", help=i18n.t("cli.help.tasks"), description=i18n.t("cli.help.tasks-forms")
    )
    tasks_sub = tasks.add_subparsers(dest="subcommand", metavar=action, required=True)

    p = tasks_sub.add_parser("list", help=i18n.t("cli.help.tasks-list"))
    p.add_argument("--app-id", help=i18n.t("cli.help.tasks-list-app-id"))
    p.add_argument(
        "--limit", type=int, default=5, help=i18n.t("cli.help.tasks-list-limit")
    )
    p.add_argument("--since", help=i18n.t("cli.help.tasks-list-since"))
    p.add_argument("--brief", action="store_true", help=i18n.t("cli.help.tasks-list-brief"))
    p.set_defaults(handler=cmd_tasks_list)

    p = tasks_sub.add_parser("get-group", help=i18n.t("cli.help.tasks-get-group"))
    p.add_argument("task_id", metavar="TASK_ID", help=i18n.t("cli.help.arg.task-id"))
    p.set_defaults(handler=cmd_tasks_get_group)

    # tech ----------------------------------------------------------------
    tech = sub.add_parser("tech", help=i18n.t("cli.help.tech"))
    tech_sub = tech.add_subparsers(dest="subcommand", metavar=action, required=True)

    p = tech_sub.add_parser("get", help=i18n.t("cli.help.tech-get"))
    p.add_argument("app_id", nargs="?", metavar="APP_ID", help=i18n.t("cli.help.arg.app-id"))
    p.set_defaults(handler=cmd_tech_get)

    p = tech_sub.add_parser("set", help=i18n.t("cli.help.tech-set"))
    p.add_argument("app_id", metavar="APP_ID", help=i18n.t("cli.help.arg.app-id-required"))
    p.add_argument("version", metavar="VERSION", help=i18n.t("cli.help.arg.tech-version"))
    p.set_defaults(handler=cmd_tech_set)

    # debug-adapter -------------------------------------------------------
    p = sub.add_parser("debug-adapter", help=i18n.t("cli.help.debug-adapter"))
    p.set_defaults(handler=cmd_debug_adapter)

    # plugins -------------------------------------------------------------
    p = sub.add_parser("plugins", help=i18n.t("cli.help.plugins"))
    p.set_defaults(handler=cmd_plugins)

    # self-update ---------------------------------------------------------
    # The bare flag stops the servers alone; the running commands of other sessions are ended
    # only when asked for by name, `--stop-holders=all`.
    from .selfupdate import STOP_MODES, STOP_SERVERS

    p = sub.add_parser("self-update", help=i18n.t("cli.help.self-update"))
    p.add_argument("--version", help=i18n.t("cli.help.self-update-version"))
    p.add_argument("--stop-holders", nargs="?", const=STOP_SERVERS, choices=STOP_MODES,
                   help=i18n.t("cli.help.selfupdate-stop"))
    p.set_defaults(handler=cmd_self_update)

    # mcp ----------------------------------------------------------------
    p = sub.add_parser("mcp", help=i18n.t("cli.help.mcp"))
    p.set_defaults(handler=cmd_mcp)

    # plugins ------------------------------------------------------------
    # Last of all: the commands of the core are already in place, and a name
    # clash with any of them is caught right here. What did not load travels on
    # the parser for main and in the defaults for the `plugins` diagnostics.
    registered, failures = add_plugin_commands(sub, discover)
    parser.plugin_failures = failures
    parser.set_defaults(plugin_commands=registered, plugin_failures=failures)

    return parser


def main(argv=None):
    """The CLI entry point; returns the exit code of the process."""
    _reconfigure_streams()
    if argv is None:
        argv = sys.argv[1:]
    argv = _hoist_global_options(argv)
    # The language is needed BEFORE build_parser: the help (help=) is assembled in the chosen
    # language. So argv is prescanned for --lang; env and the locale are taken into account by
    # t() itself through current_lang() while the parser is being built.
    i18n.set_lang(i18n.lang_from_argv(argv))
    try:
        parser = build_parser()
    except ElemctlError as error:
        return _fail({"error": str(error)})
    argv = _move_plugin_prefix_aliases(argv, parser.get_default("plugin_commands") or ())
    # A plugin that did not load is left out of the parser rather than taking it down.
    # A call to a command that is missing while plugins failed gets the usual JSON
    # refusal naming them: the command may well have been theirs.
    failures = getattr(parser, "plugin_failures", None) or []
    missing = _missing_plugin_command(parser, argv, failures)
    if missing is not None:
        return _fail(missing)
    try:
        args = parser.parse_args(argv)
    except SystemExit as refusal:
        # argparse has already said its piece and is leaving; the hint about the
        # shape of the call is added on the way out, where it is still readable.
        if refusal.code:
            hint = _action_first_hint(parser, argv)
            if hint:
                _progress(hint)
        raise
    # Pin the language again, now out of the parsed arguments: argparse also accepts
    # abbreviations (--lan en), which the prescan does not catch; for the runtime this is the
    # authoritative source.
    i18n.set_lang(args.lang)  # None keeps the env / locale / ru order
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help(sys.stderr)
        return 1
    # An error keeps going to stderr with --json as well, and stdout stays empty:
    # a failure that answered the machine channel with a document would be read by
    # a pipeline as an answer, and the exit code alone would be left to say otherwise.
    guard = _json_only() if getattr(args, "json", False) else contextlib.nullcontext()
    try:
        with _silenced(getattr(args, "quiet", False)), guard:
            # Not a silent skip: every command names the plugins left out. `plugins`
            # carries them in its answer, and the MCP server names them in its own log.
            if handler not in (cmd_plugins, cmd_mcp):
                for failure in failures:
                    _progress(i18n.t(
                        "cli.plugin-failed", source=failure.source, error=failure.error
                    ))
            result = handler(args)
        return 0 if result is None else int(result)
    except ApiError as error:
        return _fail(error.to_dict())
    except ElemctlError as error:
        return _fail({"error": str(error)})
    except OSError as error:
        return _fail({"error": str(error)})


if __name__ == "__main__":
    sys.exit(main())
