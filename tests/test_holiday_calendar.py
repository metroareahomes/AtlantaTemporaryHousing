from datetime import date
from app.holiday_calendar import is_holiday, desired_changes

def test_holiday_dates_repeat_annually():
    for year in (2026, 2027, 2028, 2029):
        assert is_holiday(date(year, 1, 1))
        assert is_holiday(date(year, 12, 25))
        assert not is_holiday(date(year, 1, 2))
        assert not is_holiday(date(year, 12, 31))
    assert is_holiday(date(2026, 11, 26))
    assert is_holiday(date(2027, 11, 25))

def test_new_year_cross_year_bookings():
    class DB:
        def query(self, sql, args):
            assert "p.owner_scope IN ('Mike','Kurt')" in sql
            assert args == ('2026-12-18',)
            return [
                {'listing_id':1, 'arrival_date':'2026-12-29','departure_date':'2027-01-01'},
                {'listing_id':2, 'arrival_date':'2027-01-01','departure_date':'2027-01-12'},
                {'listing_id':3, 'arrival_date':'2026-12-23','departure_date':'2026-12-25'},
                {'listing_id':4, 'arrival_date':'2027-01-02','departure_date':'2027-01-10'},
            ]
    assert desired_changes(DB(),date(2026,12,18)) == {
        (1,'2027-01-01','closedOnArrival'),
        (2,'2027-01-01','closedOnDeparture'),
        (3,'2026-12-25','closedOnArrival'),
    }
