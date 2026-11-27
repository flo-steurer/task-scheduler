from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from autoscheduler.domain import TodoistTask
from autoscheduler.ports import ProjectInfo
from autoscheduler.todoist import item_to_task
from autoscheduler.todoist.mapping import DAY_DURATION_MINUTES, project_from_json

VIENNA = ZoneInfo("Europe/Vienna")


@pytest.mark.parametrize(
    ("due", "local_date", "utc_time"),
    [
        ({"date": "2026-07-01"}, date(2026, 7, 1), None),
        (
            {"date": "2026-07-01T10:00:00.123456", "timezone": None},
            date(2026, 7, 1),
            datetime(2026, 7, 1, 8, 0, 0, 123456, tzinfo=UTC),
        ),
        (
            {"date": "2026-03-29T02:30:00", "timezone": None},
            date(2026, 3, 29),
            datetime(2026, 3, 29, 1, 30, tzinfo=UTC),
        ),
        (
            {"date": "2026-07-01T02:00:00Z", "timezone": "America/New_York"},
            date(2026, 6, 30),
            datetime(2026, 7, 1, 2, tzinfo=UTC),
        ),
        (
            {"date": "2026-07-01T22:30:00Z", "timezone": "Invalid/TZ"},
            date(2026, 7, 2),
            datetime(2026, 7, 1, 22, 30, tzinfo=UTC),
        ),
    ],
)
def test_due_variants(due, local_date, utc_time):
    task = item_to_task({"id": "task", "due": due}, VIENNA)

    assert task.due_date == local_date
    assert task.due_datetime == utc_time
    if task.due_datetime is not None:
        assert task.due_datetime.tzinfo is UTC


def test_map_full_item():
    task = item_to_task(
        {
            "id": 10,
            "content": "Send report",
            "description": "Include estimates",
            "project_id": 20,
            "section_id": 30,
            "parent_id": 40,
            "labels": ["work", "review"],
            "priority": "4",
            "due": {"date": "2026-08-01", "string": "every month", "is_recurring": True},
            "deadline": {"date": "2026-08-02", "lang": "en"},
            "duration": {"amount": 2, "unit": "day"},
            "responsible_uid": 50,
            "added_at": "2026-07-01T10:15:30.123456Z",
            "updated_at": "2026-07-02T11:00:00+02:00",
            "completed_at": "2026-07-03T14:00:00",
            "checked": True,
            "child_order": 3,
            "future_field": {"anything": True},
        },
        VIENNA,
    )

    assert task == TodoistTask(
        id="10",
        content="Send report",
        description="Include estimates",
        project_id="20",
        section_id="30",
        parent_id="40",
        labels=["work", "review"],
        priority=4,
        due_date=date(2026, 8, 1),
        due_string="every month",
        due_is_recurring=True,
        deadline=date(2026, 8, 2),
        duration_minutes=2 * DAY_DURATION_MINUTES,
        responsible_uid="50",
        added_at=datetime(2026, 7, 1, 10, 15, 30, 123456, tzinfo=UTC),
        updated_at=datetime(2026, 7, 2, 9, tzinfo=UTC),
        completed_at=datetime(2026, 7, 3, 14, tzinfo=UTC),
        checked=True,
        child_order=3,
    )
    assert DAY_DURATION_MINUTES == 480


@pytest.mark.parametrize(
    "item",
    [
        {},
        dict.fromkeys(
            [
                "description",
                "project_id",
                "section_id",
                "parent_id",
                "responsible_uid",
                "labels",
                "priority",
                "due",
                "deadline",
                "duration",
                "added_at",
                "updated_at",
                "completed_at",
                "child_order",
            ]
        ),
    ],
)
def test_item_defaults_for_missing_and_null_fields(item):
    assert item_to_task({"id": "task", **item}, VIENNA) == TodoistTask(id="task", content="")


@pytest.mark.parametrize("due", ["tomorrow", {}, {"date": "broken", "is_recurring": True}])
def test_malformed_due_is_logged_and_ignored(due, caplog):
    task = item_to_task({"id": "bad-due", "due": due}, VIENNA)

    assert task == TodoistTask(id="bad-due", content="")
    assert "Ignoring malformed Todoist due date for task bad-due" in caplog.text


def test_project_mapping_distinguishes_archival_and_deletion():
    assert project_from_json({"id": 1, "name": "Archived", "is_archived": True}) == ProjectInfo(
        id="1", name="Archived"
    )
    assert project_from_json({"id": "2", "is_deleted": True}) == ProjectInfo(
        id="2", name="", is_deleted=True
    )
