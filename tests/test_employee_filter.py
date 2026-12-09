"""Retrieving one employee's vouchers from iERP's Name dropdown.

The option list below is copied from the live CashPayVouchers.aspx Name filter
(it genuinely contains two different "ABHISHEK VERMA" people, 2833 and 2132).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import erp.fetch_vouchers as fv
from erp.erp_client import ERPNavigationError
from erp.fetch_vouchers import match_employee_option, select_employee

OPTIONS: list[tuple[str, str]] = [
    ("", "<ALL>"),
    ("2329", "AAKANKSHA SHARMA - 2329"),
    ("2361", "AAQUIB AHMAD KHAN AHMAD SAYEED KHAN - 2361"),
    ("1805", "AATISH - 1805"),
    ("1496", "ABHIJAI SRIVASTAVA - 1496"),
    ("2072", "ABHIMANYU - 2072"),
    ("2761", "ABHINAV - 2761"),
    ("2833", "ABHISHEK VERMA - 2833"),
    ("2158", "ABHISHEK DUBEY - 2158"),
    ("2572", "ABHISHEK GAUTAM - 2572"),
    ("1108", "ABHISHEK JANGID - 1108"),
    ("2805", "ABHISHEK KUMAR TIVARI - 2805"),
    ("2963", "ABHISHEK PRAKASH PANDEY - 2963"),
    ("2525", "ABHISHEK SINGH - 2525"),
    ("2260", "ABHISHEK SRIVASTAVA - 2260"),
    ("2132", "ABHISHEK VERMA - 2132"),
]


# ------------------------------------------------------------------ matching


@pytest.mark.parametrize(
    "wanted, expected_code",
    [
        ("2572", "2572"),                         # ERP code
        (" 2572 ", "2572"),                       # stray spaces
        ("ABHISHEK GAUTAM", "2572"),              # name as printed
        ("abhishek gautam", "2572"),              # case-insensitive
        ("Abhishek   Gautam", "2572"),            # collapsed whitespace
        ("ABHISHEK GAUTAM - 2572", "2572"),       # whole option text
        ("GAUTAM", "2572"),                       # unique partial
        ("AATISH", "1805"),                       # single-word name
        ("AAQUIB AHMAD KHAN AHMAD SAYEED KHAN", "2361"),
    ],
)
def test_employee_is_found_by_code_or_name(wanted: str, expected_code: str) -> None:
    hit = match_employee_option(OPTIONS, wanted)
    assert hit is not None and hit[0] == expected_code


@pytest.mark.parametrize("wanted", ["ABHISHEK VERMA", "ABHISHEK", "abhishek verma"])
def test_two_people_with_the_same_name_are_never_guessed(wanted: str) -> None:
    """iERP has two ABHISHEK VERMA. Picking one at random would check the wrong
    person's vouchers, so an ambiguous name must match nothing."""
    assert match_employee_option(OPTIONS, wanted) is None


@pytest.mark.parametrize("wanted", ["", "   ", "9999", "NOBODY HERE", "<ALL>", "ALL"])
def test_unknown_blank_and_the_all_placeholder_match_nothing(wanted: str) -> None:
    assert match_employee_option(OPTIONS, wanted) is None


def test_code_is_matched_on_the_code_not_anywhere_in_the_text() -> None:
    # 2132 is ABHISHEK VERMA's code; 1108 must not win because "1108" is elsewhere.
    assert match_employee_option(OPTIONS, "2132")[1] == "ABHISHEK VERMA - 2132"
    assert match_employee_option([("7", "TEAM 2572 LEAD - 7")], "2572") is None


# ------------------------------------------------------------- the dropdown


class FakeSelect:
    def __init__(self, options=OPTIONS, value=""):
        self.options, self._value, self.selected = options, value, []

    def count(self):
        return 1

    def evaluate(self, _script):
        return [list(o) for o in self.options]

    def input_value(self):
        return self._value

    def select_option(self, value=None):
        self.selected.append(value)
        self._value = value


class FakePage:
    def __init__(self, select=None):
        self.select, self.url, self.waits = select if select is not None else FakeSelect(), "http://ierp/list", 0

    def locator(self, _sel):
        return SimpleNamespace(first=self.select)

    def wait_for_load_state(self, _state):
        self.waits += 1


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    from config import load_config

    return load_config()


def test_blank_employee_selects_all_so_everyone_is_listed(cfg) -> None:
    """iERP defaults this box to the signed-in user, so leaving it alone would
    silently return only that person's vouchers."""
    page = FakePage(FakeSelect(value="2154"))
    assert select_employee(page, cfg, None) == "<ALL>"
    assert page.select.selected == [""]


def test_chosen_employee_is_selected_and_page_reloads(cfg) -> None:
    page = FakePage(FakeSelect(value=""))
    assert select_employee(page, cfg, "2572") == "ABHISHEK GAUTAM - 2572"
    assert page.select.selected == ["2572"] and page.waits == 1


def test_already_selected_employee_is_not_reselected(cfg) -> None:
    page = FakePage(FakeSelect(value="2572"))
    select_employee(page, cfg, "ABHISHEK GAUTAM")
    assert page.select.selected == [] and page.waits == 0


def test_ambiguous_name_stops_the_run_and_lists_the_candidates(cfg) -> None:
    with pytest.raises(ERPNavigationError) as err:
        select_employee(FakePage(), cfg, "ABHISHEK VERMA")
    msg = str(err.value)
    assert "ABHISHEK VERMA - 2833" in msg and "ABHISHEK VERMA - 2132" in msg
    assert "matches 2 people" in msg and "ERP code" in msg


def test_unknown_employee_stops_the_run(cfg) -> None:
    with pytest.raises(ERPNavigationError, match="not found"):
        select_employee(FakePage(), cfg, "Priya Nonexistent")


# --------------------------------------------------------------- plumbing


def test_employee_reaches_both_cash_and_tour_filters(monkeypatch, cfg) -> None:
    """The employee must be applied on the iERP page itself, not by filtering
    the grid afterwards (the grid is paginated, so a later page would be missed)."""
    import erp.fetch_tour_vouchers as ftv

    seen: list[str | None] = []
    monkeypatch.setattr(fv, "navigate_to_cash_pay_vouchers", lambda *a, **k: None)
    monkeypatch.setattr(ftv, "navigate_to_tour_vouchers", lambda *a, **k: None)
    monkeypatch.setattr(fv, "select_employee", lambda page, cfg, emp: seen.append(emp) or "x")
    monkeypatch.setattr(ftv, "select_employee", lambda page, cfg, emp: seen.append(emp) or "x")
    monkeypatch.setattr(fv, "find_first_visible_locator", lambda *a, **k: SimpleNamespace(click=lambda: None))
    monkeypatch.setattr(ftv, "find_first_visible_locator", lambda *a, **k: SimpleNamespace(click=lambda: None))
    monkeypatch.setattr(fv, "read_stable_content", lambda page: "<html></html>")
    monkeypatch.setattr(ftv, "read_stable_content", lambda page: "<html></html>")
    monkeypatch.setattr(fv, "_set_filter_date", lambda *a, **k: True)
    monkeypatch.setattr(ftv, "_set_date", lambda *a, **k: True)

    class P(FakePage):
        def locator(self, sel):
            return SimpleNamespace(first=SimpleNamespace(count=lambda: 0, is_checked=lambda: False))

    fv.filter_vouchers(P(), cfg, "01-Dec-2026", "09-Dec-2026", employee="2572")
    ftv.filter_tour_vouchers(P(), cfg, "01-Dec-2026", "09-Dec-2026", employee="2572")
    assert seen == ["2572", "2572"]
