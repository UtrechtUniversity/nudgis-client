#!/usr/bin/env python3
"""Add/remove categories on UU videos selected by video or channel OID in a CSV.

CSV headers (case-insensitive): video,channel,add_category,remove_category
Each row may contain a video OID, a channel OID, or both. Channels include
videos in descendant channels. Empty category cells mean no change. Repeat a
row to request multiple categories. Only videos in the selected top-level
faculties selected from an interactive menu are processed. Categories are
matched case-insensitively, but the spelling from the CSV is sent to the server
(which may require allowed labels).

Example:
  python examples/uu_mass_update_categories.py --conf ubicast.json \\
    --csv changes.csv --report report.csv
Choose faculties at the prompt. Add --apply to make changes; otherwise only a
CSV preview is written.
"""

import argparse
import csv
from datetime import datetime
import os
from pathlib import Path
import re
import sys

try:
    from nudgisclient import NudgisClient, NudgisRequestError
except ModuleNotFoundError:
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from nudgisclient import NudgisClient, NudgisRequestError

HEADERS = ('video', 'channel', 'add_category', 'remove_category')
REPORT_FIELDS = ('video_oid', 'video_title', 'channel_oid', 'faculty', 'action',
                 'category', 'status', 'reason')


def read_requests(path, separator=None):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        sample = stream.read(4096)
        stream.seek(0)
        if separator is None:
            try:
                separator = csv.Sniffer().sniff(sample, delimiters=',;\t').delimiter
            except csv.Error:
                separator = ','
        reader = csv.DictReader(stream, delimiter=separator)
        if not reader.fieldnames:
            raise ValueError('CSV has no header')
        names = {name.strip().casefold(): name for name in reader.fieldnames}
        if set(names) != set(HEADERS) or len(reader.fieldnames) != len(HEADERS):
            raise ValueError(f'CSV headers must be: {", ".join(HEADERS)}')
        requests = []
        for number, row in enumerate(reader, 2):
            if None in row:
                raise ValueError(f'Row {number}: too many columns')
            values = {header: (row[names[header]] or '').strip() for header in HEADERS}
            if not any(values.values()):
                continue
            if not (values['video'] or values['channel']):
                raise ValueError(f'Row {number}: video or channel OID required')
            if not (values['add_category'] or values['remove_category']):
                raise ValueError(f'Row {number}: a category is required')
            requests.append(values)
    return requests


def faculty_of(channels):
    by_oid = {channel['oid']: channel for channel in channels}
    result = {}
    for oid in by_oid:
        seen = set()
        current = oid
        while current in by_oid and current not in seen:
            seen.add(current)
            parent = by_oid[current].get('parent_oid')
            if not parent or parent not in by_oid:
                break
            current = parent
        if current in seen and by_oid[current].get('parent_oid') in seen:
            raise ValueError(f'Channel hierarchy has a cycle at {oid}')
        result[oid] = current
    return result


def prepare(catalog, requests, selected):
    channels = {channel['oid']: channel for channel in catalog['channels']}
    videos = {video['oid']: video for video in catalog['videos']}
    channel_by_input = {oid.casefold(): oid for oid in channels}
    video_by_input = {oid.casefold(): oid for oid in videos}
    roots = faculty_of(catalog['channels'])
    by_parent = {}
    for video in videos.values():
        by_parent.setdefault(video.get('parent_oid'), []).append(video)
    children = {}
    for channel in channels.values():
        children.setdefault(channel.get('parent_oid'), []).append(channel['oid'])

    records = []
    planned = {}
    labels = {
        category.strip().casefold(): category.strip()
        for video in videos.values()
        for category in (video.get('categories') or '').split('\n')
        if category.strip()
    }

    def record(video, action, category, status, reason=''):
        parent = video.get('parent_oid')
        records.append({
            'video_oid': video['oid'], 'video_title': video.get('title', ''),
            'channel_oid': parent or '',
            'faculty': channels.get(roots.get(parent), {}).get('title', ''),
            'action': action, 'category': category, 'status': status, 'reason': reason,
        })
        return len(records) - 1

    for row in requests:
        targets = []
        if row['video']:
            video = videos.get(video_by_input.get(row['video'].casefold()))
            if video is None:
                records.append(dict.fromkeys(REPORT_FIELDS, '') | {
                    'video_oid': row['video'], 'status': 'not_found',
                    'reason': 'Video OID not found in catalog',
                })
            else:
                targets.append(video)
        if row['channel']:
            channel_oid = channel_by_input.get(row['channel'].casefold())
            if channel_oid is None:
                records.append(dict.fromkeys(REPORT_FIELDS, '') | {
                    'channel_oid': row['channel'], 'status': 'not_found',
                    'reason': 'Channel OID not found in catalog',
                })
            else:
                stack = [channel_oid]
                while stack:
                    oid = stack.pop()
                    targets.extend(by_parent.get(oid, []))
                    stack.extend(children.get(oid, []))
        for video in targets:
            for action, column in (('remove', 'remove_category'), ('add', 'add_category')):
                category = row[column]
                if not category:
                    continue
                if roots.get(video.get('parent_oid')) not in selected:
                    record(video, action, category, 'outside_faculty', 'Not in selected faculties')
                    continue
                key = (video['oid'], action, category.casefold())
                if key in planned:
                    continue
                existing = {
                    cat.strip().casefold(): cat.strip()
                    for cat in (video.get('categories') or '').split('\n') if cat.strip()
                }
                if (action == 'add' and category.casefold() in existing) or (
                    action == 'remove' and category.casefold() not in existing
                ):
                    index = record(video, action, category, 'skipped',
                                   'Already present' if action == 'add' else 'Not present')
                else:
                    # Use the stored label for removals and an existing catalog spelling for additions.
                    actual = (existing if action == 'remove' else labels).get(category.casefold(), category)
                    index = record(video, action, actual, 'pending', 'Would update')
                planned[key] = index
    for oid, action, category in planned:
        if (oid, 'remove' if action == 'add' else 'add', category) in planned:
            raise ValueError(f'Conflicting add/remove of {category} on video {oid}')
    return records


def apply_changes(client, records):
    groups = {}
    for index, row in enumerate(records):
        if row['status'] == 'pending':
            groups.setdefault((row['action'], row['category']), []).append(index)
    for (action, category), indices in groups.items():
        oids = [records[index]['video_oid'] for index in indices]
        try:
            result = client.api('catalog/bulk-update-categories/', method='post', data={
                'oids': ','.join(oids), 'action': action, 'category': category,
            })
        except NudgisRequestError as error:
            for index in indices:
                records[index]['status'] = 'error'
                records[index]['reason'] = str(error)
            continue
        updated = result.get('updated', {})
        for index in indices:
            row = records[index]
            if row['video_oid'] in updated:
                row['status'] = 'updated'
                row['reason'] = ''
            else:
                row['status'] = 'error'
                row['reason'] = 'Server did not confirm update'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--conf', required=True, help='Nudgis configuration file')
    parser.add_argument('--csv', required=True, type=Path, help='Input CSV with video and/or channel OIDs')
    parser.add_argument('--csv-separator', help='Input delimiter (default: auto-detect comma, semicolon or tab)')
    parser.add_argument('--report', type=Path, help='Output CSV path (default: timestamped in current directory)')
    parser.add_argument('--apply', action='store_true', help='Apply changes; default is dry run')
    args = parser.parse_args(argv)
    client = NudgisClient(args.conf)
    print('Fetching catalog to list faculties...', flush=True)
    catalog = client.get_catalog('flat')
    faculties = sorted((ch for ch in catalog['channels'] if not ch.get('parent_oid')),
                       key=lambda ch: ch['title'])
    print('\nAvailable faculties:')
    print('  0. All faculties')
    for number, faculty in enumerate(faculties, 1):
        print(f'  {number}. {faculty["title"]}')
    choice = input('\nSelect faculties to process (0 for all, or comma/space separated numbers): ').strip()
    if not choice or choice == '0':
        selected = {faculty['oid'] for faculty in faculties}
        print('\nProcessing: All faculties')
    else:
        parts = re.split(r'[\s,]+', choice)
        if any(not part.isdigit() for part in parts):
            parser.error('Select faculties by number, separated by commas or spaces')
        indices = {int(part) for part in parts}
        if 0 in indices or any(index < 1 or index > len(faculties) for index in indices):
            parser.error(f'Invalid faculty selection: {choice}')
        selected = {faculties[index - 1]['oid'] for index in indices}
        print('\nProcessing: ' + ', '.join(faculties[index - 1]['title'] for index in sorted(indices)))
    requests = read_requests(args.csv, args.csv_separator)
    records = prepare(catalog, requests, selected)
    pending = sum(row['status'] == 'pending' for row in records)
    video_count = len({row['video_oid'] for row in records if row['video_oid']})
    print(f'{pending} category changes selected across {video_count} videos')
    if args.apply and pending:
        if input('Apply these changes? [y/N] ').strip().casefold() in ('y', 'yes'):
            apply_changes(client, records)
        else:
            print('Cancelled; writing dry-run report.')
    report = args.report or Path(f'uu_categories_report_{datetime.now():%Y%m%d_%H%M%S}.csv')
    with report.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=REPORT_FIELDS)
        writer.writeheader()
        writer.writerows(records)
    print(f'Report: {report}')
    for status in sorted({row['status'] for row in records}):
        print(f'{status}: {sum(row["status"] == status for row in records)}')


if __name__ == '__main__':
    main()
