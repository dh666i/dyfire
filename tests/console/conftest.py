import pytest


@pytest.fixture(scope='module')
def browser_store():
    from tests.console.test_web_fixture import UserFixture

    fixture = UserFixture()
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.tearDown()
