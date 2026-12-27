"""Account supplier API clients (SMM services retain their separate workflow)."""
from . import smm
from .accounts import AccountSupplier, get_provider


def list_providers() -> list[str]:
    return ['hstore', 'dark', 'djekxa', *smm.panels()]
