import os
import tempfile

# Must be set before the app is imported: the API tests use a throwaway database.
_tmp = tempfile.mkdtemp()
os.environ.update(DATABASE_URL=f"sqlite:///{_tmp}/test.db", ADMIN_PASSWORD="test-password-123",
                  SCHEDULER_ENABLED="false", SMS_GATEWAY="simulation", SECRET_KEY="test-secret")

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.gateway import GatewayResult, SmsGateway, StatusResult  # noqa: E402
from app.models import Base, configure_sqlite, seed_defaults  # noqa: E402


class FakeGateway(SmsGateway):
    """Scriptable gateway: queue results with .script(...); defaults to success."""
    name = "fake"

    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self.results: list[GatewayResult] = []
        self.statuses: dict[str, StatusResult] = {}

    def script(self, *results: GatewayResult):
        self.results.extend(results)

    def send(self, to, message):
        self.sent.append((to, message))
        if self.results:
            return self.results.pop(0)
        return GatewayResult(True, message_id=f"m{len(self.sent)}", state="submitted")

    def get_status(self, message_id):
        return self.statuses.get(message_id)

    def is_available(self):
        return True, "ok"


@pytest.fixture
def db():
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    configure_sqlite(engine)
    Base.metadata.create_all(engine)
    with sessionmaker(engine, expire_on_commit=False)() as session:
        seed_defaults(session)
        yield session


@pytest.fixture
def gw():
    return FakeGateway()
