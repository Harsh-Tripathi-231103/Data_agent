import os

from azure.identity import (
    DefaultAzureCredential,
    InteractiveBrowserCredential,
    TokenCachePersistenceOptions,
)


def _cache_options() -> TokenCachePersistenceOptions:
    return TokenCachePersistenceOptions(name="fabric-data-agent")


def get_credential():
    auth_mode = os.environ.get("AIPROJECT_AUTH", "browser").lower()
    if auth_mode == "default":
        return DefaultAzureCredential(cache_persistence_options=_cache_options())
    return InteractiveBrowserCredential(cache_persistence_options=_cache_options())
