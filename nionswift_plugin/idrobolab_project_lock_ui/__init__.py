"""Nion Swift plug-in `idrobolab_project_lock_ui`: the Extension that installs the project lock (library: idrobolab_project_lock)."""

# standard libraries
import typing

# third party libraries
# None

# local libraries
from idrobolab_project_lock import Patches


class ProjectLockExtension:
    """Wraps Swift's project open and close when it is loaded, and unwraps them when Swift unloads it."""

    extension_id = "idrobolab.project_lock"

    def __init__(self, api_broker: typing.Any) -> None:
        failure = Patches.install()
        self.__notice = Patches.InactiveNotice(failure) if failure else None

    def close(self) -> None:
        if self.__notice:
            self.__notice.close()
            self.__notice = None
        Patches.uninstall()
