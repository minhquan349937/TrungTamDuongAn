"""Import the supplied VB DOCX into MySQL, preserving each child goal's suggestions.

Default: validate source and catalog. --apply: back up, apply V23, import and verify.
Existing ESDM activities and plan selections are preserved.
"""
import argparse
import hashlib
import json
import uuid
from datetime import datetime
from pathlib import Path

from import_esdm_activities import ROOT, db, docker, literal, normalized, parse


def activity_rows():
    return db("SELECT JSON_OBJECT('id',id,'goal_id',goal_id,'name',name,'description',description,"
              "'is_active',is_active,'created_at',created_at) FROM suggested_activities ORDER BY id;")


def verify(goals):
    rows = db("SELECT JSON_OBJECT('specific_goal_id',l.specific_goal_id,'name',a.name,"
              "'goal_id',a.goal_id,'active',a.is_active,'position',l.display_order) "
              "FROM suggested_activity_specific_goals l JOIN suggested_activities a ON a.id=l.activity_id "
              "ORDER BY l.specific_goal_id,l.display_order,a.id;")
    by_child = {}
    for row in map(json.loads, rows.splitlines()):
        by_child.setdefault(row['specific_goal_id'], []).append(row)
    for goal in goals:
        actual = by_child.get(goal['id'], [])
        assert [a['name'] for a in actual] == goal['activities'], f"Activity mismatch: {goal['id']}"
        assert all(a['active'] == 1 and a['goal_id'] == goal['goal_id'] for a in actual)
    print("Verified all 3690 activity names, source order and correct child/parent associations.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('docx', type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    goals = parse(args.docx, id_prefix='SG', expected_count=738)
    rows = db("SELECT JSON_OBJECT('id',sg.id,'code',sg.code,'name',sg.description,"
              "'goal_id',g.id,'program',p.code) FROM specific_goals sg "
              "JOIN goals g ON g.id=sg.goal_id JOIN program_level_domains ld ON ld.id=g.level_domain_id "
              "JOIN program_levels l ON l.id=ld.program_level_id JOIN programs p ON p.id=l.program_id;")
    catalog = {row['id']: row for row in map(json.loads, rows.splitlines())}
    for goal in goals:
        actual = catalog.get(goal['id'])
        assert actual and actual['program'] == 'VB', f"Missing/wrong program: {goal['id']}"
        assert actual['code'] == goal['code'], f"Code mismatch: {goal['id']}"
        assert normalized(actual['name']) == normalized(goal['name']), f"Name mismatch: {goal['id']}"
        goal['goal_id'] = actual['goal_id']
    print('Validated 738 VB child goals and 3690 suggestions; all IDs, codes and descriptions match.')
    if args.verify:
        verify(goals)
    if not args.apply:
        return

    before = set(activity_rows().splitlines())
    plans_before = db('SELECT JSON_OBJECT(\'id\',id,\'plan_goal_id\',plan_goal_id,\'activity_id\',activity_id,'
                      '\'name\',name_snapshot,\'description\',description_snapshot,\'note\',note,'
                      '\'position\',display_order) FROM plan_goal_activities ORDER BY id;')
    backup_dir = ROOT / 'database' / '.backups'
    backup_dir.mkdir(exist_ok=True)
    backup = backup_dir / f"before_vb_activities_{datetime.now():%Y%m%d_%H%M%S}.sql"
    dump = docker('export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec mysqldump -uroot '
                  '--single-transaction --routines --triggers --events --hex-blob '
                  '--set-gtid-purged=OFF --default-character-set=utf8mb4 "$MYSQL_DATABASE"')
    backup.write_text(dump, encoding='utf-8')
    print(f'Backup: {backup}')
    db((ROOT / 'database/mysql/migrations/V23__activity_specific_goal_links.sql').read_text(encoding='utf-8'))

    values = []
    for goal in goals:
        for order, name in enumerate(goal['activities']):
            # Reuse the activity under its parent, while retaining exact child links.
            activity_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"duong-an/vb/{goal['goal_id']}/{name}"))
            fields = (activity_id, goal['goal_id'], goal['id'], name)
            values.append('(' + ','.join(map(literal, fields)) + ',' + str(order) + ')')
    sql = """SET NAMES utf8mb4;
START TRANSACTION;
CREATE TEMPORARY TABLE vb_activity_import (
 id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
 goal_id VARCHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
 specific_goal_id VARCHAR(8) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
 name VARCHAR(255) COLLATE utf8mb4_0900_ai_ci NOT NULL,
 display_order INT NOT NULL,
 PRIMARY KEY (specific_goal_id,display_order)
) ENGINE=InnoDB;
INSERT INTO vb_activity_import(id,goal_id,specific_goal_id,name,display_order) VALUES
""" + ',\n'.join(values) + ';\n' + """
INSERT INTO suggested_activities(id,goal_id,name)
SELECT DISTINCT s.id,s.goal_id,s.name FROM vb_activity_import s
WHERE NOT EXISTS (SELECT 1 FROM suggested_activities a WHERE a.goal_id=s.goal_id AND a.name=s.name);
INSERT INTO suggested_activity_goals(activity_id,goal_id)
SELECT DISTINCT a.id,s.goal_id FROM vb_activity_import s
JOIN suggested_activities a ON a.goal_id=s.goal_id AND a.name=s.name
WHERE NOT EXISTS (SELECT 1 FROM suggested_activity_goals l WHERE l.activity_id=a.id AND l.goal_id=s.goal_id);
INSERT INTO suggested_activity_specific_goals(activity_id,specific_goal_id,display_order)
SELECT a.id,s.specific_goal_id,s.display_order FROM vb_activity_import s
JOIN suggested_activities a ON a.goal_id=s.goal_id AND a.name=s.name
WHERE NOT EXISTS (SELECT 1 FROM suggested_activity_specific_goals l
                  WHERE l.activity_id=a.id AND l.specific_goal_id=s.specific_goal_id);
CREATE TEMPORARY TABLE vb_import_guard (n INT CHECK(n=3690));
INSERT INTO vb_import_guard
SELECT COUNT(*) FROM vb_activity_import s
JOIN suggested_activities a ON a.goal_id=s.goal_id AND a.name=s.name AND a.is_active=1
JOIN suggested_activity_goals parent ON parent.activity_id=a.id AND parent.goal_id=s.goal_id
JOIN suggested_activity_specific_goals l ON l.activity_id=a.id
 AND l.specific_goal_id=s.specific_goal_id AND l.display_order=s.display_order;
SELECT 'verified_child_activity_links',n FROM vb_import_guard;
COMMIT;
"""
    print(db(sql).strip())
    assert before <= set(activity_rows().splitlines()), 'An existing activity changed'
    assert plans_before == db('SELECT JSON_OBJECT(\'id\',id,\'plan_goal_id\',plan_goal_id,\'activity_id\',activity_id,'
                              '\'name\',name_snapshot,\'description\',description_snapshot,\'note\',note,'
                              '\'position\',display_order) FROM plan_goal_activities ORDER BY id;')
    verify(goals)
    data_dir = ROOT / 'database/mysql/data'
    data_dir.mkdir(exist_ok=True)
    manifest = dict(source=args.docx.name, sha256=hashlib.sha256(args.docx.read_bytes()).hexdigest(),
                    program='VB', target_type='SPECIFIC_GOAL', goals=goals)
    (data_dir / 'vb_suggested_activities.json').write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'Committed; {len(before)} existing activities and all plan activity selections preserved.')


if __name__ == '__main__':
    main()
