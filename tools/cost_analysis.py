"""Estimate IRIS operating costs from a local JSON model or summarize a Core backup."""

import argparse
import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date
from decimal import Decimal, DecimalException, ROUND_HALF_UP
from pathlib import Path


QUANTITY_BASES = {'call', 'month'}
EVIDENCE = {'assumption', 'observed', 'official', 'unknown'}
CENT = Decimal('0.01')


def number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, str, Decimal)):
        raise ValueError(f'{label} must be a non-negative number')
    result = Decimal(value)
    if not result.is_finite() or result < 0:
        raise ValueError(f'{label} must be a non-negative finite number')
    return result


def amount(value, label):
    status = value['status']
    source = value['source']
    if status not in EVIDENCE or not isinstance(source, str) or not source.strip():
        raise ValueError(f'{label} requires a valid evidence status and source')
    if status == 'unknown' and value['value'] is None:
        return None
    if status == 'unknown':
        raise ValueError(f'{label} must be null when its status is unknown')
    return number(value['value'], label)


def money(value):
    return None if value is None else str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def price_charge(charge, rate_spec, calls):
    name = charge['name']
    basis = charge['basis']
    if basis not in QUANTITY_BASES:
        raise ValueError(f'{name} basis must be call or month')
    quantity_spec = charge['quantity']
    quantity = amount(quantity_spec, f'{name} quantity')
    rate = amount(rate_spec, f'{name} rate')
    units_per_rate = number(rate_spec['per_units'], f'{name} per_units')
    if not units_per_rate:
        raise ValueError(f'{name} per_units must be positive')

    multiplier = calls if basis == 'call' else 1
    monthly_quantity = Decimal(0) if multiplier == 0 else None
    if quantity is not None:
        monthly_quantity = quantity * multiplier
    cost = None
    if monthly_quantity == 0 or rate == 0:
        cost = Decimal(0)
    elif monthly_quantity is not None and rate is not None:
        cost = monthly_quantity * rate / units_per_rate
    return cost, {
        'name': name, 'category': charge['category'], 'basis': basis,
        'quantity': quantity_spec, 'unit': rate_spec['unit'], 'rate': rate_spec,
        'monthly_quantity': None if monthly_quantity is None else str(monthly_quantity),
        'monthly_cost': money(cost),
    }


def estimate(config):
    currency = config['currency']
    if not isinstance(currency, str) or not re.fullmatch(r'[A-Z]{3}', currency):
        raise ValueError('currency must be a three-letter uppercase code')
    talk = amount(config['talk_seconds_per_call'], 'talk_seconds_per_call')
    rates = config['rates']
    result = []
    for scenario in config['scenarios']:
        charges = config.get('common_charges', []) + scenario['charges']
        names = [charge['name'] for charge in charges]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate charges in {scenario['name']}")
        for calls in scenario.get('monthly_calls', config['monthly_calls']):
            if type(calls) is not int or calls < 0:
                raise ValueError('monthly_calls must contain non-negative integers')
            minutes = None if talk is None else talk * calls / 60
            monthly_by_category = defaultdict(Decimal)
            per_call_charges = per_month_charges = Decimal(0)
            lines = []
            for charge in charges:
                cost, line = price_charge(charge, rates[charge['rate']], calls)
                lines.append(line)
                if cost is not None:
                    monthly_by_category[line['category']] += cost
                    if line['basis'] == 'call':
                        per_call_charges += cost
                    else:
                        per_month_charges += cost
            total = per_call_charges + per_month_charges
            per_call = total / calls if calls else None
            missing = [line['name'] for line in lines if line['monthly_cost'] is None]
            result.append({
                'scenario': scenario['name'], 'calls': calls, 'currency': currency,
                'talk_minutes': None if minutes is None else str(minutes),
                'talk_seconds_per_call': config['talk_seconds_per_call'],
                'included_monthly_cost': money(total),
                'included_per_call_charges_monthly_cost': money(per_call_charges),
                'included_per_month_charges_monthly_cost': money(per_month_charges),
                'included_cost_per_call': money(per_call),
                'included_cost_per_talk_minute': money(total / minutes if minutes else None),
                'included_cost_per_1000_calls': money(per_call * 1000 if per_call is not None else None),
                'included_monthly_by_category': {key: money(value) for key, value in monthly_by_category.items()},
                'unpriced_charges': missing, 'charges': lines,
            })
    return result


def core_usage(path, start, end):
    """Summarize the cohort of Asterisk-managed calls started in [start, end), UTC."""
    if start >= end:
        raise ValueError('the end date must be after the start date')
    uri = path.resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        required = {'asterisk_managed', 'started_at', 'connected_at', 'ended_at'}
        columns = {row[1] for row in db.execute('PRAGMA table_info(calls)')}
        if not required <= columns:
            raise ValueError('this Core database lacks the Asterisk call markers or timestamps')
        row = db.execute('''
            WITH cohort AS (
                SELECT julianday(connected_at) AS connected, julianday(ended_at) AS ended
                FROM calls
                WHERE asterisk_managed = 1 AND started_at >= ? AND started_at < ?
            )
            SELECT COUNT(*), COUNT(ended), COUNT(connected),
                   COUNT(CASE WHEN ended >= connected THEN 1 END),
                   COALESCE(SUM(CASE WHEN ended >= connected THEN ROUND((ended - connected) * 86400, 3) END), 0)
            FROM cohort
        ''', (start.isoformat(), end.isoformat())).fetchone()
    calls, ended, connected, timed, seconds = row
    seconds = round(seconds, 3)
    return {
        'source': 'Core SQLite calls, Asterisk-managed cohort by start date (UTC)',
        'start_utc_inclusive': start.isoformat(), 'end_utc_exclusive': end.isoformat(),
        'calls': calls, 'calls_with_end': ended, 'calls_with_connection': connected,
        'calls_with_valid_connected_duration': timed, 'connected_seconds': seconds,
        'mean_connected_seconds_per_timed_call': round(seconds / timed, 3) if timed else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    calculate = commands.add_parser('estimate', help='calculate costs at each configured load')
    calculate.add_argument('config', type=Path)
    calculate.add_argument('--summary', action='store_true', help='print one row per scenario and load')
    usage = commands.add_parser('core-usage', help='read only aggregate timestamps from a Core SQLite backup')
    usage.add_argument('database', type=Path)
    usage.add_argument('--start', type=date.fromisoformat, required=True, help='inclusive UTC date (YYYY-MM-DD)')
    usage.add_argument('--end', type=date.fromisoformat, required=True, help='exclusive UTC date (YYYY-MM-DD)')
    args = parser.parse_args()
    try:
        if args.command == 'estimate':
            config = json.loads(args.config.read_text(encoding='utf-8-sig'), parse_float=Decimal)
            output = estimate(config)
            if args.summary:
                print('scenario | calls | currency | included/month | included/call | included/talk min | included/1000 calls | unpriced')
                fields = ('scenario', 'calls', 'currency', 'included_monthly_cost', 'included_cost_per_call',
                          'included_cost_per_talk_minute', 'included_cost_per_1000_calls')
                for row in output:
                    values = [str(row[key]) if row[key] is not None else '-' for key in fields]
                    print(' | '.join([*values, ', '.join(row['unpriced_charges']) or '-']))
                return
        else:
            output = core_usage(args.database, args.start, args.end)
        print(json.dumps(output, indent=2, default=str))
    except (OSError, ValueError, TypeError, KeyError, DecimalException, sqlite3.Error) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
