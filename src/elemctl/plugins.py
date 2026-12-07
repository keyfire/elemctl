"""elemctl extension points: what external packages add to the core.

Two entry point groups, and the core declares neither of them in its own
pyproject.toml - it only reads them:

- "elemctl.debug_adapter" - the directory of the platform debug adapter. The
  public elemctl does not ship the proprietary jar files of the 1C:Element
  adapter; the value of the entry point is either a path (Path/str) or a function
  without arguments that returns one. The path is a directory containing a repo/
  subdirectory with the adapter jars (the ready-made value of
  xbsl.debug.adapterPath for the XBSL VS Code extension).
- "elemctl.commands" - commands of the plugin. The value is a Command, a list of
  them, or a function without arguments returning either. ONE declaration gives
  both surfaces: the core builds a CLI subcommand and an MCP tool out of it, and
  knows nothing about what the command does. That is where a command belongs when
  it is about someone's own environment - internal circuits, other systems,
  stands - and therefore has no place in a public core.

The declaration in the pyproject.toml of the plugin package:

    [project.entry-points."elemctl.debug_adapter"]
    package-name = "my_package:adapter_root"

    [project.entry-points."elemctl.commands"]
    package-name = "my_package.commands:commands"

The ELEMCTL_NO_PLUGINS=1 environment variable turns plugin discovery off - a run
with the regular capabilities of the core only.

A failure to load an entry point is an error (PluginError), not a silent skip: a
tool that quietly lost a plugin would leave the user without debugging and without
an explanation of the reason. For the commands the error stays with its plugin
(discover_commands): the CLI and the MCP server leave that plugin out, name it, and
keep working with the core and the plugins that did load.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path

from . import i18n
from .errors import PluginError

DEBUG_ADAPTER_GROUP = "elemctl.debug_adapter"
COMMANDS_GROUP = "elemctl.commands"
ENV_DISABLE = "ELEMCTL_NO_PLUGINS"

# The argument types a command may declare. The set is deliberately small: every
# one of them has to survive both argparse and a JSON schema of an MCP tool.
ARGUMENT_TYPES = (str, int, float, bool)

# The field of a command result that the CLI takes as the exit code of the process
# (see exit_code). Spelled with a dash, like the keys of the deploy and probe reports.
# A plugin that also runs on an older core can tell by the absence of this name that
# the process code there follows "ok" alone.
EXIT_CODE_FIELD = "exit-code"

# The main class of the platform's Java debug adapter; the VS Code extension runs it
# as a stdio DAP over the classpath from the adapter directory.
ADAPTER_MAIN_CLASS = "com.e1c.g5rt.debugger.adapter.App"

# The surface a command is called from, as CommandContext.surface names it. A plugin that
# also runs on an older core finds no such attribute there and reads it with
# getattr(context, "surface", None).
SURFACE_CLI = "cli"
SURFACE_MCP = "mcp"

# A positional argument may be multiple (Argument.multiple): it takes several values, and its
# cli_alias key may be repeated. An older core refuses such a declaration with a PluginError and
# leaves the whole plugin out, and hasattr(Argument, "multiple") cannot tell that core from this
# one: the field is there already, for options alone. A plugin that also runs on an older core
# reads getattr(plugins, "POSITIONAL_MULTIPLE", False) before declaring one.
POSITIONAL_MULTIPLE = True

_FALSY = {"", "0", "false", "no"}


def disabled() -> bool:
    """Whether plugin discovery is turned off (ELEMCTL_NO_PLUGINS)."""
    return os.environ.get(ENV_DISABLE, "").strip().lower() not in _FALSY


def _points(group: str) -> list[EntryPoint]:
    if disabled():
        return []
    return sorted(entry_points(group=group), key=lambda ep: ep.name)


def _load(ep: EntryPoint):
    try:
        return ep.load()
    except Exception as exc:
        raise PluginError(i18n.t(
            "plugins.entry-point-failed",
            name=ep.name, group=ep.group, value=ep.value, error=exc,
        )) from exc


def _call_factory(ep: EntryPoint, factory):
    """Call the function an entry point names, the way loading it is guarded.

    Only the loading used to be wrapped. A plugin written for a newer core fails in the
    call instead: it declares a field the installed core does not know yet, and a bare
    TypeError reached the reader as a Python traceback.
    """
    try:
        return factory()
    except Exception as exc:
        from . import __version__  # the package is initialized by the time a plugin loads

        raise PluginError(i18n.t(
            "plugins.factory-failed",
            name=ep.name, group=ep.group, value=ep.value,
            error=f"{type(exc).__name__}: {exc}", version=__version__,
        )) from exc


def debug_adapter_paths() -> list[Path]:
    """Debug adapter directories declared by external packages (ordered by entry point name).

    The value of an entry point is a path or a function without arguments that returns
    a path. The directory is not validated here (whether the adapter jars are in place) -
    that is what debug_adapter_path does; the full list is needed for diagnostics (the
    plugins command).
    """
    paths: list[Path] = []
    for ep in _points(DEBUG_ADAPTER_GROUP):
        target = _load(ep)
        if callable(target):
            target = _call_factory(ep, target)
        paths.append(Path(target))
    return paths


def has_adapter_jars(path: Path) -> bool:
    """Whether the directory has a repo/ subdirectory with the platform debug adapter jars."""
    repo = path / "repo"
    if not repo.is_dir():
        return False
    return any(repo.glob("com.e1c.g5rt.debugger.adapter*.jar"))


def debug_adapter_path() -> Path | None:
    """The first declared adapter directory with jars inside; None when there is no plugin.

    The returned path is the ready-made adapterPath value for the VS Code extension:
    a directory containing a repo/ subdirectory with the adapter jar files.
    """
    for path in debug_adapter_paths():
        if has_adapter_jars(path):
            return path
    return None


# -- commands of a plugin -------------------------------------------------------


@dataclass
class Argument:
    """An argument of a plugin command - one declaration for both surfaces.

    name - "--stand" for an option or "stand" for a positional argument; the CLI
    gets it as it is, the MCP tool gets the same name with the dashes stripped and
    the inner ones turned into underscores (argparse does exactly that for dest).
    type - one of ARGUMENT_TYPES; bool means a flag (store_true in the CLI, a
    boolean with a default of False in MCP), so a positional argument cannot be
    one. required works for both kinds: a positional argument is optional
    (nargs="?") unless it has required=True.

    cli_alias - a key synonym of a positional argument, CLI only: "--page" lets
    "wiki-get --page 123" reach the same value as "wiki-get 123". The
    MCP tool keeps the single parameter it always had (see mcp_server._plugin_tool)
    - the alias changes what the CLI parser accepts, nothing about the declared
    arguments themselves. cli.add_plugin_commands builds the two forms as a
    mutually exclusive pair sharing one dest: both at once, or neither of a
    required argument, is a parser refusal rather than a silent pick of one over
    the other. Only a positional argument may declare one - an option already has
    a name to call it by, and Command.validate rejects the rest: an alias on an
    option, one that does not start with a dash, or one that collides with
    another argument's own flag.

    cli_prefix_alias is a CLI-only alias for an option that takes a value. It is
    accepted before or after this subcommand. Both option names fill the same
    parameter and follow the same rules for repeated values.

    multiple - the argument takes several values, and the command gets the list of
    what was given, in the order of the command line. An option may be given more
    than once: "wiki-attach --file a.png --file b.png" hands over ["a.png",
    "b.png"], and the CLI builds it with action="append". A positional argument
    takes its values one after another: "wiki-get 123 456" hands over both, one
    value or more (nargs="+") when it is required and any number (nargs="*")
    otherwise. Its cli_alias key may be repeated the way an option is, "wiki-get
    --page 123 --page 456", and the two forms stay mutually exclusive. An absent
    argument hands over the declared default as a list, or [] without one, and the
    MCP tool gets an array of the declared type. An argument without it takes one
    value: its option given again with a different value is a refusal of the
    parser, and the same value given again passes (cli._OneValue). The option used
    to keep the last value it got, which is how a command asked to upload seven
    files uploaded one. A flag may not be multiple, since a flag given twice says no
    more than a flag given once. The default is None, a list or a tuple, never a
    bare value, and the command line replaces it rather than adding to it. A plugin
    that also runs on an older core checks hasattr(Argument, "multiple") before
    declaring a multiple option: the dataclass there refuses the keyword, and the
    whole plugin is left out. A multiple positional argument needs
    POSITIONAL_MULTIPLE as well, since a core that knows the field for options
    refuses it on a positional one.
    """

    name: str
    help: str = ""
    type: type = str
    default: object = None
    required: bool = False
    choices: tuple = ()
    cli_alias: str = ""
    multiple: bool = False
    cli_prefix_alias: str = ""

    @property
    def is_option(self) -> bool:
        return self.name.startswith("-")

    @property
    def dest(self) -> str:
        """The name of the value: what argparse puts into the namespace."""
        return self.name.lstrip("-").replace("-", "_")

    @property
    def value_default(self):
        """The default of the value: False for a flag, a new list for a multiple argument,
        otherwise the declared one.

        The list is built on every call, so a handler that appends to what it got
        cannot hand the items over to the next call.
        """
        if self.type is bool:
            return bool(self.default)
        if self.multiple:
            return list(self.default or ())
        return self.default


def _global_options() -> dict:
    """The global options of the CLI by the value name each one fills: {dest: option}.

    These are the options the CLI accepts anywhere on the command line, so the list is
    read from cli rather than copied here: an option the core adds there is refused to a
    plugin by the same change. Imported on the call, since cli imports this module at its
    top.
    """
    from .cli import _GLOBAL_FLAGS, _GLOBAL_OPTIONS

    return {Argument(option).dest: option for option in _GLOBAL_OPTIONS + _GLOBAL_FLAGS}


def _cli_namespace():
    """What the CLI itself keeps in the parse of a plugin command: (value names, options).

    Read off the parser of cli (cli.plugin_namespace) rather than listed here, for the
    reason _global_options gives. Imported on the call for the same reason as well.
    """
    from .cli import plugin_namespace

    return plugin_namespace()


@dataclass
class Command:
    """A command of a plugin: a CLI subcommand and an MCP tool from one declaration.

    handler is called as handler(context, **values), where context is a
    CommandContext and values are the arguments by their dest. The returned value
    has to be JSON-serializable: the CLI prints it, the MCP tool returns it. The
    exit code of the CLI comes from the result too (see exit_code): an integer from
    0 to 255 in its "exit-code" field is taken as it is, and without one a dict with
    "ok": False ends with 1 - the same convention the reports of deploy and probe
    follow. The MCP tool hands the field over with the rest of the result. The
    handler never ends the process itself: the same function runs inside the MCP
    server, where a SystemExit leaves the call without an answer and takes the
    server down with it.

    mcp=False leaves the command in the CLI only (for one that makes no sense to
    an agent - an interactive one, say). source is filled in by discovery: the
    name of the entry point the command arrived through.
    """

    name: str
    help: str
    handler: object
    arguments: list = field(default_factory=list)
    mcp: bool = True
    mcp_name: str = ""
    source: str = ""

    @property
    def tool_name(self) -> str:
        """The name of the MCP tool: the explicit one or the command name with underscores."""
        return self.mcp_name or self.name.replace("-", "_")

    def validate(self, where=""):
        """Check the declaration; a violation is a PluginError naming the source.

        The check is made at discovery time rather than at the moment of a call:
        a plugin that declares a command wrongly must be visible right away, not
        when somebody happens to run it.

        An argument may not take a global option of the core (see _global_options):
        not as an option, not as the value name of a positional argument and not as
        a cli_alias. The CLI moves such an option in front of the subcommand and
        parses it itself, and a subcommand writes its values into the namespace of
        the root parser. `--timeout 5` of a plugin reached neither side: the core
        took the value and the default of the plugin's own option overwrote it. A
        positional argument named `timeout` handed its value to the core instead,
        and an `--env-file` of its own gave the MCP tool a second `env_file`, which
        stopped the server from starting.

        Nor may it take a value name the CLI keeps beside the command (`handler`,
        `command`, `plugin_command` and the rest, cli.plugin_namespace) or an option the
        subparser answers itself (-h, --help). A positional `handler` replaced the
        function main calls with a string, and the call ended in a TypeError; an option
        `--help` stopped the parser of the whole CLI from being built.
        """
        if not self.name or not isinstance(self.name, str):
            raise PluginError(i18n.t("plugins.command-name-required", where=where))
        if not callable(self.handler):
            raise PluginError(
                i18n.t("plugins.command-handler-required", where=where, name=self.name)
            )
        reserved = _global_options()
        taken_names, taken_options = _cli_namespace()
        # A global option has a refusal of its own, the one that names the option, so the
        # list of taken names this refusal offers leaves the global options out.
        kept_names = ", ".join(sorted(taken_names - set(reserved)))
        seen = set()
        flags = []
        for argument in self.arguments:
            if not isinstance(argument, Argument):
                raise PluginError(i18n.t(
                    "plugins.not-an-argument", where=where, name=self.name, value=argument
                ))
            if argument.type not in ARGUMENT_TYPES:
                raise PluginError(i18n.t(
                    "plugins.argument-type-unsupported",
                    where=where, name=self.name, argument=argument.name,
                    type=getattr(argument.type, "__name__", argument.type),
                    supported=", ".join(t.__name__ for t in ARGUMENT_TYPES),
                ))
            if argument.type is bool and not argument.is_option:
                raise PluginError(i18n.t(
                    "plugins.flag-must-be-option",
                    where=where, name=self.name, argument=argument.name,
                ))
            if argument.multiple and argument.type is bool:
                raise PluginError(i18n.t(
                    "plugins.multiple-flag",
                    where=where, name=self.name, argument=argument.name,
                ))
            if argument.multiple and not isinstance(argument.default, (list, tuple, type(None))):
                raise PluginError(i18n.t(
                    "plugins.multiple-default",
                    where=where, name=self.name, argument=argument.name,
                    default=repr(argument.default),
                ))
            if argument.dest in seen:
                raise PluginError(i18n.t(
                    "plugins.argument-duplicate",
                    where=where, name=self.name, argument=argument.dest,
                ))
            seen.add(argument.dest)
            if argument.cli_alias and argument.is_option:
                raise PluginError(i18n.t(
                    "plugins.alias-needs-positional",
                    where=where, name=self.name, argument=argument.name,
                ))
            if argument.cli_alias and not argument.cli_alias.startswith("-"):
                raise PluginError(i18n.t(
                    "plugins.alias-not-an-option",
                    where=where, name=self.name, argument=argument.name,
                    alias=argument.cli_alias,
                ))
            prefix_alias = argument.cli_prefix_alias
            if prefix_alias and (
                not argument.is_option or argument.type is bool
                or not prefix_alias.startswith("--") or len(prefix_alias) == 2
                or "=" in prefix_alias or any(char.isspace() for char in prefix_alias)
            ):
                raise PluginError(i18n.t(
                    "plugins.prefix-alias-needs-valued-option",
                    where=where, name=self.name, argument=argument.name, alias=prefix_alias,
                ))
            clash = reserved.get(argument.dest)
            label = argument.name
            alias = argument.cli_alias or prefix_alias
            if clash is None and alias in reserved.values():
                clash = alias
                field = "cli_alias" if argument.cli_alias else "cli_prefix_alias"
                label = f"{argument.name} ({field} {alias})"
            if clash is not None:
                raise PluginError(i18n.t(
                    "plugins.global-option-taken",
                    where=where, name=self.name, argument=label, option=clash,
                    options=", ".join(reserved.values()),
                ))
            if argument.dest in taken_names:
                raise PluginError(i18n.t(
                    "plugins.value-name-taken",
                    where=where, name=self.name, argument=argument.name,
                    dest=argument.dest, names=kept_names,
                ))
            argument_flags = [argument.name] if argument.is_option else []
            if alias:
                argument_flags.append(alias)
            flags.extend(argument_flags)
            for flag in argument_flags:
                if flag in taken_options:
                    raise PluginError(i18n.t(
                        "plugins.option-taken",
                        where=where, name=self.name, argument=argument.name, option=flag,
                        options=", ".join(taken_options),
                    ))
        # Collected in a second pass rather than checked against "seen" above: a plugin
        # is free to declare the alias before the option it happens to collide with, and
        # the order must not decide whether the mistake is caught. Left uncaught, it would
        # surface as a bare argparse.ArgumentError the moment the CLI parser is built -
        # not a PluginError, and not only for the plugin's own command, since the parser
        # is shared by the whole CLI.
        duplicates = {flag for flag in flags if flags.count(flag) > 1}
        if duplicates:
            raise PluginError(i18n.t(
                "plugins.alias-duplicate",
                where=where, name=self.name, flags=", ".join(sorted(duplicates)),
            ))
        return self


def exit_code(result) -> int:
    """The exit code of the CLI process for the result of a plugin command.

    A dict result may name its code in EXIT_CODE_FIELD, and an integer from 0 to 255
    there is taken as it is. A command with three outcomes needs that: a comparison
    that found nothing, one that found differences and a step that failed before
    anything was compared. With "ok" alone the last two share exit code 1, and a
    pipeline reads nothing but the code. The field wins when it disagrees with "ok",
    because it is the field that names a code.

    Anything else in the field is not a code, and the rule of the core reports
    applies: "ok": False is 1, the rest is 0. A bool does not count, since Python
    takes True for the integer 1, and neither does a number past 255: POSIX keeps
    only the low eight bits of an exit status, so 256 would arrive as success.
    """
    if not isinstance(result, dict):
        return 0
    code = result.get(EXIT_CODE_FIELD)
    if isinstance(code, int) and not isinstance(code, bool) and 0 <= code <= 255:
        return int(code)
    return 1 if result.get("ok") is False else 0


class CommandContext:
    """What a plugin command gets from the core: the configuration, a client, progress.

    The client is built on the first request and cached: a command that never
    reaches the platform (a local check, work with files) must not demand
    connection credentials. log is a callback for progress lines - in the CLI it
    goes to stderr, in MCP it is collected into the log field of the answer.

    surface says which of the two called the command: SURFACE_CLI for a subcommand,
    SURFACE_MCP for a tool, None when the context was built by someone else (a test,
    a library caller). A plugin used to tell them apart only by the shape of log,
    and log is the core's to change. The value decides nothing in the core itself.

    env_file is the path to the .env file chosen for this invocation (from --env-file
    in the CLI, or from the tool's env_file parameter / the server's startup --env-file
    in MCP), or "" when none was named.
    """

    def __init__(
        self, config, *, client=None, client_factory=None, log=None, surface=None, env_file=""
    ):
        self.config = config
        self.surface = surface
        self.env_file = str(env_file) if env_file else ""
        self._client = client
        self._client_factory = client_factory
        self._log = log or (lambda message: None)

    @property
    def client(self):
        """The platform client of this environment."""
        if self._client is None:
            if self._client_factory is None:
                raise PluginError(i18n.t("plugins.no-client"))
            self._client = self._client_factory(self.config)
        return self._client

    def log(self, message):
        """Report a progress line."""
        self._log(str(message))


@dataclass
class PluginFailure:
    """An entry point whose commands did not load: its name and the reason."""

    source: str
    error: PluginError

    def to_dict(self) -> dict:
        return {"source": self.source, "error": str(self.error)}


def _entry_point_commands(ep: EntryPoint) -> list[Command]:
    """The commands of one entry point, validated; any flaw is a PluginError.

    All or nothing: a plugin half registered is harder to read than a plugin that did
    not load, so one bad command leaves the whole entry point out.
    """
    loaded = _load(ep)
    target = loaded
    if not isinstance(loaded, Command) and callable(loaded):
        target = _call_factory(ep, lambda: _listed(loaded()))
    items = [target] if isinstance(target, Command) else target
    if isinstance(items, (str, bytes)) or not hasattr(items, "__iter__"):
        raise PluginError(i18n.t("plugins.not-commands", name=ep.name, value=items))
    commands: list[Command] = []
    for item in items:
        if not isinstance(item, Command):
            raise PluginError(i18n.t("plugins.not-commands", name=ep.name, value=item))
        item.source = ep.name
        commands.append(item.validate(where=ep.name))
    return commands


def _listed(result):
    """A factory result with any generator run through, inside the guarded call."""
    if isinstance(result, Command) or isinstance(result, (str, bytes)):
        return result
    return list(result) if hasattr(result, "__iter__") else result


def discover_commands() -> tuple[list[Command], list[PluginFailure]]:
    """The commands of every entry point that loads, and the failures of the rest.

    A broken plugin used to take the whole CLI down: the parser is built before any
    command runs, so no command worked, the core ones included. Here each entry point
    stands alone. What did not load is returned as a PluginFailure rather than skipped,
    and the surfaces name it: the CLI on stderr and in `elemctl plugins`, the MCP server
    in its log. A silent skip would leave the user without the plugin and without the
    reason.
    """
    commands: list[Command] = []
    failures: list[PluginFailure] = []
    for ep in _points(COMMANDS_GROUP):
        try:
            commands.extend(_entry_point_commands(ep))
        except PluginError as error:
            failures.append(PluginFailure(ep.name, error))
    return commands, failures


def plugin_commands() -> list[Command]:
    """Commands declared by external packages (ordered by entry point name).

    The value of an entry point is a Command, a list of them or a function
    without arguments returning either. Every command is validated right here -
    see Command.validate. The strict form of discover_commands: the first entry
    point that fails is raised as its PluginError.
    """
    commands, failures = discover_commands()
    if failures:
        raise failures[0].error
    return commands
