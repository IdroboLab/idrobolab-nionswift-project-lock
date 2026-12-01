"""The wrappers that put the project lock into Nion Swift, and the guard that installs them only into a Swift they fit.

Swift has no hook for opening or closing a project, so three of its functions are wrapped when the plug-in loads:

1. `ProjectReference.load_project` takes the lock before the project is read, and attaches it to the `Project` built.
2. `Project.close` releases the lock attached to that `Project`.
3. `Application.__show_project_error_dialog` (private) shows the lock dialogs instead of "Unable to open project" while
   a `ProjectLockedError` is being handled.

Install is all-or-nothing: if the installed nionswift is outside the range this plug-in declares, or a function or
parameter a wrapper depends on is missing, nothing is installed, one line is logged and the user is told.
"""

from __future__ import annotations

# standard libraries
import dataclasses
import gettext
import importlib
import importlib.metadata
import inspect
import logging
import sys
import typing

# third party libraries
import packaging.requirements
import packaging.utils

# local libraries
from nion.utils import Registry

from idrobolab_project_lock import Dialogs
from idrobolab_project_lock import ProjectLock

_ = gettext.gettext

DISTRIBUTION = "idrobolab-nionswift-project-lock"
LOCK_ATTRIBUTE = "_idrobolab_project_lock"

# what the wrappers and dialogs call: (module, attribute path in it, parameters the code names).
REQUIRED: typing.Sequence[tuple[str, str, tuple[str, ...]]] = (
    ("nion.swift.model.Profile", "ProjectReference.load_project", ()),
    ("nion.swift.model.Profile", "ProjectReference.project", ()),
    ("nion.swift.model.Profile", "ProjectReference.path", ()),
    ("nion.swift.model.Profile", "IndexProjectReference.project_path", ()),
    ("nion.swift.model.Project", "Project.close", ()),
    ("nion.swift.Application", "Application._Application__show_project_error_dialog", ("completion_fn",)),
    ("nion.swift.Application", "Application._enter_prevent_close_state", ()),
    ("nion.swift.Application", "Application._exit_prevent_close_state", ()),
    ("nion.swift.Application", "Application.switch_project_reference", ()),
    ("nion.swift.Application", "Application.show_choose_project_dialog", ()),
    ("nion.swift.Application", "Application.show_ok_cancel_dialog", ("ok_text", "completion_fn")),
    ("nion.swift.Application", "Application.show_ok_dialog", ()),
)


@dataclasses.dataclass(frozen=True)
class _Patch:
    owner: type
    name: str
    original: typing.Any
    wrapper: typing.Any


_patches: list[_Patch] = list()


def check_compatibility() -> str | None:
    """Check that the installed nionswift is the one this plug-in declares and has what the wrappers use.

    Returns None when it fits, else a stable description of the first check that failed. Never raises.
    """
    try:
        requirements = importlib.metadata.requires(DISTRIBUTION) or list()
        requirement = next((r for r in map(packaging.requirements.Requirement, requirements) if packaging.utils.canonicalize_name(r.name) == "nionswift"), None)
        if requirement is None:
            return f"the metadata of {DISTRIBUTION} does not name nionswift"
        version = importlib.metadata.version("nionswift")
        if not requirement.specifier.contains(version, prereleases=True):
            return f"nionswift {version} is outside the range {requirement.specifier}"
    except Exception as e:  # also a run from a source tree, which has no metadata
        return f"nionswift version check failed ({type(e).__name__}: {e})"
    for module_name, path, parameters in REQUIRED:
        try:
            target: typing.Any = importlib.import_module(module_name)
            for part in path.split("."):
                target = getattr(target, part)
        except Exception:
            return f"target {module_name}.{path} is missing"
        for parameter in parameters:
            try:
                has_parameter = parameter in inspect.signature(target).parameters
            except (TypeError, ValueError):
                has_parameter = False
            if not has_parameter:
                return f"target {module_name}.{path} has no parameter {parameter}"
    return None


def install() -> str | None:
    """Wrap the three functions of Swift. Returns None when they are wrapped (this call or an earlier one).

    Otherwise the compatibility check failed: nothing is installed, the failure is logged and returned.
    """
    if _patches:
        return None
    failure = check_compatibility()
    if failure:
        logging.getLogger("loader").error(f"Project lock plug-in inactive: {failure}")
        return failure

    from nion.swift import Application
    from nion.swift.model import Profile
    from nion.swift.model import Project

    original_load_project = Profile.ProjectReference.load_project
    original_close = Project.Project.close
    # spelled out: the method is private to Application, so its attribute name is mangled
    original_error_dialog: typing.Callable[..., None] = getattr(Application.Application, "_Application__show_project_error_dialog")

    def load_project(self: Profile.ProjectReference, *args: typing.Any, **kwargs: typing.Any) -> None:
        if not isinstance(self, Profile.IndexProjectReference) or self.project is not None or self.project_path is None:
            return original_load_project(self, *args, **kwargs)
        lock = ProjectLock.ProjectLock.acquire(ProjectLock.get_lock_path(self.project_path), self)
        try:
            original_load_project(self, *args, **kwargs)
        finally:
            if lock:
                project = self.project
                if project is None:
                    lock.release()
                else:
                    setattr(project, LOCK_ATTRIBUTE, lock)

    def close(self: Project.Project) -> None:
        try:
            original_close(self)
        finally:
            lock: ProjectLock.ProjectLock | None = getattr(self, LOCK_ATTRIBUTE, None)
            if lock:
                setattr(self, LOCK_ATTRIBUTE, None)
                lock.release()

    def show_project_error_dialog(self: Application.Application, *args: typing.Any, **kwargs: typing.Any) -> None:
        error = sys.exception()
        if isinstance(error, ProjectLock.ProjectLockedError):
            Dialogs.show_lock_dialog(self, error, kwargs.get("completion_fn"), original_error_dialog)
        else:
            original_error_dialog(self, *args, **kwargs)

    patches = [
        _Patch(Profile.ProjectReference, "load_project", original_load_project, load_project),
        _Patch(Project.Project, "close", original_close, close),
        _Patch(Application.Application, "_Application__show_project_error_dialog", original_error_dialog, show_project_error_dialog),
    ]
    for patch in patches:
        setattr(patch.owner, patch.name, patch.wrapper)
    _patches.extend(patches)
    return None


def uninstall() -> None:
    """Restore the wrapped functions that are still this plug-in's wrappers. Does nothing when nothing is installed."""
    for patch in reversed(_patches):
        if patch.owner.__dict__.get(patch.name) is patch.wrapper:
            setattr(patch.owner, patch.name, patch.original)
    _patches.clear()


class InactiveNotice:
    """Tells the user, in one dialog when the first document window opens, that the plug-in is inactive.

    The project has opened by then, unprotected. The application is not registered yet while plug-ins load, so the
    notice waits for it, then for a window.
    """

    def __init__(self, failure: str) -> None:
        self.__failure = failure
        self.__application: typing.Any = None
        self.__listener: typing.Any = Registry.listen_component_registered_event(self.__component_registered)

    def close(self) -> None:
        if self.__listener:
            self.__listener.close()
            self.__listener = None
        self.__release_handler()

    def __component_registered(self, component: typing.Any, component_types: typing.Set[str]) -> None:
        if "application" in component_types and self.__application is None:
            self.__application = component
            component.register_menu_handler(self.__menu_handler)

    def __menu_handler(self, document_controller: typing.Any) -> None:
        application = self.__application
        self.__release_handler()
        # the first line is fixed text, as in the lock dialogs: a label in auto-text mode judges rich text from it alone, so
        # the failure on a later line keeps `<` and `&` (a version range reads "<16.19")
        message = "\n".join([_("Project lock plug-in inactive.") + "\n", ProjectLock.clean(self.__failure, None, markup=True),
                             _("A project that another instance has open is not detected. Details are in the log.")])
        application.show_ok_dialog(_("Project Lock Plug-in Inactive"), ProjectLock.wrap(message, ProjectLock.OK_DIALOG_CHARS))

    def __release_handler(self) -> None:
        application, self.__application = self.__application, None
        if application and self.__menu_handler in application.menu_handlers:
            application.unregister_menu_handler(self.__menu_handler)
