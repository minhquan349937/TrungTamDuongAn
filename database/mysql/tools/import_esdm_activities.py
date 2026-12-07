"""Validate and import goal-specific ESDM activities from the supplied DOCX.

Default: validate only. --apply: back up the database, then import transactionally.
Requires the project's Docker Compose MySQL service (V20 through V22).
"""
import argparse
import hashlib
import json
import re
import subprocess
import unicodedata
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[3]
NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


def docker(command, sql=None):
    result = subprocess.run(
        ["docker", "compose", "exec", "-T", "mysql", "sh", "-c", command],
        input=sql, encoding="utf-8", capture_output=True, cwd=ROOT,
    )
    if result.returncode:
        raise RuntimeError(result.stderr or result.stdout)
    return result.stdout


def db(sql):
    return docker(
        'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec mysql -uroot '
        '--default-character-set=utf8mb4 --batch --raw --skip-column-names "$MYSQL_DATABASE"',
        sql,
    )


def normalized(text):
    return " ".join(unicodedata.normalize("NFC", text).split())


def literal(text):
    # Hex literals preserve Vietnamese and avoid SQL mode/escaping ambiguities.
    return "CONVERT(0x" + text.encode("utf-8").hex() + " USING utf8mb4)"


def parse(path, id_prefix="GL", expected_count=445):
    with ZipFile(path) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    goals = []
    for paragraph in root.findall(".//w:p", NS):
        text = "".join(t.text or "" for t in paragraph.findall(".//w:t", NS)).strip()
        match = re.match(r"^(\S+)\s+\[(" + re.escape(id_prefix) + r"\d+)\]\s*[\u2013-]\s*(.+)$", text)
        if match:
            code, goal_id, name = match.groups()
            marker = "[Rà soát gợi ý]"
            goals.append(dict(id=goal_id, code=code, name=name.replace(marker, "").strip(),
                              needs_review=marker in name, activities=[]))
        elif re.match(r"^\d+\.\s", text):
            if not goals:
                raise ValueError("Activity appears before a goal")
            number, name = re.match(r"^(\d+)\.\s*(.+)$", text).groups()
            assert int(number) == len(goals[-1]["activities"]) + 1, text
            assert 0 < len(name) <= 255, text
            goals[-1]["activities"].append(name)
    assert len(goals) == expected_count, f"Expected {expected_count} goals, found {len(goals)}"
    assert len({g["id"] for g in goals}) == expected_count, "Duplicate goal IDs"
    assert all(len(g["activities"]) == 5 and len(set(g["activities"])) == 5 for g in goals)
    return goals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("docx", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    goals = parse(args.docx)
    rows = db("SELECT JSON_OBJECT('id',g.id,'code',g.code,'name',g.name,'program',p.code) "
              "FROM goals g JOIN program_level_domains ld ON ld.id=g.level_domain_id "
              "JOIN program_levels l ON l.id=ld.program_level_id JOIN programs p ON p.id=l.program_id;")
    catalog = {row["id"]: row for row in map(json.loads, rows.splitlines())}
    for goal in goals:
        actual = catalog.get(goal["id"])
        assert actual and actual["program"] == "ESDM", f"Wrong program/missing goal: {goal['id']}"
        assert actual["code"] == goal["code"], f"Code mismatch: {goal['id']}"
        assert normalized(actual["name"]) == normalized(goal["name"]), f"Name mismatch: {goal['id']}"
    # One row per goal/activity; reuse an existing matching row without altering it.
    values = []
    for goal in goals:
        for name in goal["activities"]:
            activity_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"duong-an/esdm/{goal['id']}/{name}"))
            values.append("(" + ",".join(map(literal, (activity_id, goal["id"], name))) + ")")
    sql = """SET NAMES utf8mb4;
START TRANSACTION;
CREATE TEMPORARY TABLE esdm_activity_import (
 id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
 goal_id VARCHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
 name VARCHAR(255) COLLATE utf8mb4_0900_ai_ci NOT NULL
) ENGINE=InnoDB;
INSERT INTO esdm_activity_import(id,goal_id,name) VALUES
""" + ",\n".join(values) + ";\n" + """
INSERT INTO suggested_activities(id,goal_id,name)
SELECT s.id,s.goal_id,s.name FROM esdm_activity_import s
WHERE NOT EXISTS (SELECT 1 FROM suggested_activities a WHERE a.goal_id=s.goal_id AND a.name=s.name);
INSERT INTO suggested_activity_goals(activity_id,goal_id)
SELECT a.id,s.goal_id FROM esdm_activity_import s
JOIN suggested_activities a ON a.goal_id=s.goal_id AND a.name=s.name
WHERE NOT EXISTS (SELECT 1 FROM suggested_activity_goals l WHERE l.activity_id=a.id AND l.goal_id=s.goal_id);
CREATE TEMPORARY TABLE esdm_import_guard (n INT CHECK(n=2225));
INSERT INTO esdm_import_guard
SELECT COUNT(*) FROM esdm_activity_import s
JOIN suggested_activities a ON a.goal_id=s.goal_id AND a.name=s.name AND a.is_active=1
JOIN suggested_activity_goals l ON l.activity_id=a.id AND l.goal_id=s.goal_id;
SELECT 'verified_goal_activity_links',n FROM esdm_import_guard;
COMMIT;
"""
    print(f"Validated {len(goals)} ESDM goals, {len(values)} activities; all IDs, codes and goal names match.")
    print(f"Source review markers: {Counter(g['needs_review'] for g in goals)[True]} goals.")
    if not args.apply:
        print("Validation only. Add --apply to back up and import.")
        return
    backup_dir = ROOT / "database" / ".backups"
    backup_dir.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = backup_dir / f"before_esdm_activities_{stamp}.sql"
    dump = docker('export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec mysqldump -uroot '
                  '--single-transaction --routines --triggers --events --hex-blob '
                  '--set-gtid-purged=OFF --default-character-set=utf8mb4 "$MYSQL_DATABASE"')
    backup.write_text(dump, encoding="utf-8")
    print(f"Backup: {backup}")
    data_dir = ROOT / "database" / "mysql" / "data"
    data_dir.mkdir(exist_ok=True)
    manifest = dict(source=args.docx.name, sha256=hashlib.sha256(args.docx.read_bytes()).hexdigest(),
                    program="ESDM", goals=goals)
    (data_dir / "esdm_suggested_activities.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(db(sql).strip())
    print("Import committed.")


if __name__ == "__main__":
    main()
