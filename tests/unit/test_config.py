import pytest
from pydantic import ValidationError

from nexusai.core.config import Environment, Settings


def test_dev_gets_a_default_jwt_secret() -> None:
    s = Settings(_env_file=None, app_env=Environment.DEV, jwt_secret_key="")
    assert len(s.jwt_secret_key) >= 32


def test_prod_requires_a_real_jwt_secret() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env=Environment.PROD, jwt_secret_key="")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env=Environment.PROD, jwt_secret_key="short")


def test_prod_accepts_long_secret() -> None:
    s = Settings(_env_file=None, app_env=Environment.PROD, jwt_secret_key="x" * 40)
    assert s.app_env is Environment.PROD


def test_env_vars_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_ACCESS_TTL_MINUTES", "7")
    assert Settings(_env_file=None).jwt_access_ttl_minutes == 7


def test_prod_refuses_the_process_local_revocation_list() -> None:
    """A per-process list would let a logged-out token keep working on every other worker."""
    with pytest.raises(ValueError, match="SECURITY_STATE_BACKEND"):
        Settings(
            _env_file=None,
            app_env=Environment.PROD,
            jwt_secret_key="x" * 40,
            security_state_backend="memory",
        )
