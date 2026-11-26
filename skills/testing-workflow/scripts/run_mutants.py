#!/usr/bin/env python3
"""변이를 하나씩 적용해 테스트를 돌리고 원본으로 되돌린다. Git 저장소 안에서 실행한다."""

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from enum import Enum

HELP_DETAILS = """\
테스트 명령어:
  -- 뒤에 테스트 명령어를 적는다. 종료 코드를 이용해서 변이를 잡았는지 판정하므로, 테스트가 실패하면 0이 아닌 종료 코드를 반환하는 명령어여야 한다.
  예) run_mutants.py mutants.json -- npm test

변이 목록 형식:
  [
    {"file": "src/order.js", "before": "amount >= LIMIT", "after": "amount > LIMIT"}
  ]

  file    바꿀 파일의 경로(실행한 디렉터리 안에 있고 Git이 추적하는 파일)
  before  바꿀 코드(한 곳만 가리키도록 구성, 필요하면 앞뒤 코드까지 포함)
  after   바꾼 뒤의 코드

결과:
  변이마다 killed, survived, timeout 중 하나를 출력하고, 테스트 출력을 담은 로그 파일과 모든 변이의 결과를 담은 results.json 파일을 실행할 때 출력되는 임시 디렉터리에 남긴다. 모든 변이를 실행하고 원본을 되돌렸으면 0, 모든 변이를 실행하지 못했거나 원본을 되돌리지 못했으면 1, 인수가 잘못되면 2를 종료 코드로 반환한다.
"""


class MutantResult(str, Enum):
    KILLED = "killed"
    SURVIVED = "survived"
    TIMEOUT = "timeout"


class Interrupted(Exception):
    pass


def raise_interrupted(signal_number, stack_frame):
    raise Interrupted(signal.Signals(signal_number).name)


def run_git(directory, *args):
    return subprocess.run(["git", "-C", directory, *args], capture_output=True, text=True)


def is_inside_git_repository(directory):
    return run_git(directory, "rev-parse", "--is-inside-work-tree").stdout.strip() == "true"


def list_git_working_tree_changes(directory):
    return set(run_git(directory, "status", "--porcelain", "--untracked-files=all").stdout.splitlines())


def get_backup_manifest_path(directory):
    # 스크립트가 강제로 끝나도 다음 실행에서 남은 변이를 되돌릴 수 있도록 백업 매니페스트를 디렉터리마다 정해진 위치에 둔다.
    directory_digest = hashlib.sha256(directory.encode()).hexdigest()[:16]

    return os.path.join(tempfile.gettempdir(), f"run_mutants-{directory_digest}.json")


def restore_from_backup_manifest(directory):
    manifest_path = get_backup_manifest_path(directory)

    if not os.path.exists(manifest_path):
        sys.exit("되돌릴 백업이 없다.")

    with open(manifest_path, encoding="utf-8") as handle:
        backups = json.load(handle)["backups"]

    for original_path, backup_path in backups.items():
        shutil.copyfile(backup_path, original_path)
        print(f"되돌린 파일: {original_path} (백업: {backup_path})")

    os.remove(manifest_path)


def validate_mutants(mutants, working_directory):
    errors = []

    if not mutants:
        errors.append("변이 목록이 비어 있다.")

    for number, mutant in enumerate(mutants, start=1):
        mutant_id = f"M{number}"
        missing_keys = [key for key in ("file", "before", "after") if key not in mutant]

        if missing_keys:
            errors.append(f"{mutant_id}: {', '.join(missing_keys)} 항목이 없다.")
            continue

        file_path = mutant["file"]

        if os.path.commonpath([working_directory, os.path.realpath(file_path)]) != working_directory:
            errors.append(f"{mutant_id}: {file_path}는 현재 디렉터리 밖에 있다.")
            continue

        if not os.path.isfile(file_path):
            errors.append(f"{mutant_id}: {file_path} 파일이 없다.")
            continue

        if run_git(working_directory, "ls-files", "--error-unmatch", file_path).returncode != 0:
            errors.append(f"{mutant_id}: {file_path}는 Git이 추적하지 않는 파일이다.")
            continue

        with open(file_path, encoding="utf-8") as handle:
            occurrence_count = handle.read().count(mutant["before"])

        if occurrence_count != 1:
            errors.append(f"{mutant_id}: 바꿀 코드가 {file_path}에 {occurrence_count}번 있다. 앞뒤 코드까지 포함해 한 곳만 가리키게 고친다.")

    if errors:
        sys.exit("변이 목록에 문제가 있어 시작하지 않는다.\n" + "\n".join(errors))


def run_tests(command, timeout):
    # 파이썬은 수정 시각(초 단위)과 파일 크기가 같으면 이전 바이트코드 캐시를 읽으므로, 실행마다 빈 캐시 디렉터리를 쓴다.
    cache_directory = tempfile.mkdtemp(prefix="mutants-pycache-")
    environment = {**os.environ, "PYTHONPYCACHEPREFIX": cache_directory}

    try:
        completed_process = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=environment)
    except subprocess.TimeoutExpired as error:
        output = (error.stdout or b"") + (error.stderr or b"")

        return None, output.decode(errors="replace") if isinstance(output, bytes) else output
    finally:
        shutil.rmtree(cache_directory, ignore_errors=True)

    return completed_process.returncode, completed_process.stdout + completed_process.stderr


def parse_arguments():
    # 테스트 명령어에 -k 같은 옵션이 들어갈 수 있어, -- 뒤는 argparse에 넘기지 않고 그대로 테스트 명령어로 쓴다.
    arguments = sys.argv[1:]

    if "--" in arguments:
        separator_index = arguments.index("--")
        options, test_command = arguments[:separator_index], arguments[separator_index + 1:]
    else:
        options, test_command = arguments, []

    parser = argparse.ArgumentParser(
        prog="run_mutants.py",
        usage="%(prog)s MUTANTS_JSON [--timeout SECONDS] -- TEST_COMMAND...\n       %(prog)s --restore",
        description=__doc__,
        epilog=HELP_DETAILS,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False,
    )

    argument_group = parser.add_argument_group("인수")
    argument_group.add_argument("mutants_json", nargs="?", metavar="MUTANTS_JSON", help="변이 목록 JSON 파일의 경로")
    argument_group.add_argument("--timeout", type=int, default=300, metavar="SECONDS", help="테스트 명령어를 실행할 때마다 적용하는 제한 시간(초 단위, 기본값 300)")
    argument_group.add_argument("--restore", action="store_true", help="백업으로 원본 되돌리기")
    argument_group.add_argument("-h", "--help", action="help", help="도움말 출력")

    parsed_arguments = parser.parse_args(options)

    if parsed_arguments.restore and (parsed_arguments.mutants_json or test_command):
        parser.error("--restore는 변이 목록이나 테스트 명령어와 함께 쓸 수 없다.")

    if not parsed_arguments.restore and not (parsed_arguments.mutants_json and test_command):
        parser.error("변이 목록과 테스트 명령어가 필요하다.")

    if parsed_arguments.timeout <= 0:
        parser.error("--timeout은 1 이상이어야 한다.")

    return parsed_arguments.mutants_json, test_command, parsed_arguments.timeout, parsed_arguments.restore


def main():
    mutants_json, test_command, test_timeout, restore_requested = parse_arguments()
    working_directory = os.path.realpath(os.getcwd())

    if restore_requested:
        restore_from_backup_manifest(working_directory)
        return

    backup_manifest_path = get_backup_manifest_path(working_directory)

    if os.path.exists(backup_manifest_path):
        sys.exit("이전 실행이 중간에 끝나 백업이 남아 있다. run_mutants.py --restore로 파일을 되돌린 뒤 다시 실행한다.\n"
                 f"백업 매니페스트: {backup_manifest_path}")

    # 백업이 사라져도 Git으로 원본을 되찾을 수 있어야 하므로, Git이 없거나 Git 저장소가 아니면 시작하지 않는다.
    if shutil.which("git") is None:
        sys.exit("Git이 설치되어 있지 않아 변이 테스트를 시작하지 않는다.")

    if not is_inside_git_repository(working_directory):
        sys.exit("Git 저장소가 아니어서 변이 테스트를 시작하지 않는다.")

    with open(mutants_json, encoding="utf-8") as handle:
        mutants = json.load(handle)

    validate_mutants(mutants, working_directory)

    # 원본에서 테스트가 실패하면 변이를 잡았는지 구분할 수 없다.
    exit_code, output = run_tests(test_command, test_timeout)

    if exit_code != 0:
        sys.exit(f"원본에서 테스트가 실패해 변이 테스트를 시작하지 않는다.\n{output[-2000:]}")

    log_directory = tempfile.mkdtemp(prefix="mutants-log-")
    backup_directory = tempfile.mkdtemp(prefix="mutants-backup-")
    backups = {}

    for file_path in sorted({mutant["file"] for mutant in mutants}):
        backup_path = os.path.join(backup_directory, f"{len(backups) + 1}-{os.path.basename(file_path)}")
        shutil.copyfile(file_path, backup_path)
        backups[file_path] = backup_path

    with open(backup_manifest_path, "w", encoding="utf-8") as handle:
        json.dump({"backups": backups}, handle, ensure_ascii=False, indent=2)

    print(f"테스트 출력 디렉터리: {log_directory}")
    print(f"원본 백업 디렉터리: {backup_directory}")

    # 중단 신호를 받으면 프로세스가 바로 끝나 변이가 남으므로, 신호를 예외로 바꿔 변이를 적용한 파일을 되돌린 뒤 끝나게 한다.
    for signal_number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signal_number, raise_interrupted)

    changes_before_mutants = list_git_working_tree_changes(working_directory)
    mutant_results = []

    try:
        for index, mutant in enumerate(mutants, start=1):
            file_path = mutant["file"]

            try:
                with open(file_path, encoding="utf-8") as handle:
                    original_text = handle.read()

                with open(file_path, "w", encoding="utf-8") as handle:
                    handle.write(original_text.replace(mutant["before"], mutant["after"], 1))

                exit_code, output = run_tests(test_command, test_timeout)
            finally:
                shutil.copyfile(backups[file_path], file_path)

            if exit_code is None:
                result = MutantResult.TIMEOUT
            elif exit_code != 0:
                result = MutantResult.KILLED
            else:
                result = MutantResult.SURVIVED

            mutant_id = f"M{index}"
            log_path = os.path.join(log_directory, f"{mutant_id}.log")

            with open(log_path, "w", encoding="utf-8") as handle:
                handle.write(output)

            mutant_results.append({"id": mutant_id, **mutant, "result": result.value, "log": log_path})
            print(f"[{index}/{len(mutants)}] {result.value:8} {mutant_id} {file_path}: {mutant['before']!r} -> {mutant['after']!r}", flush=True)
    except Interrupted as error:
        print(f"{error} 신호를 받아 중단한다. 변이를 적용한 파일은 원본으로 되돌렸다.")

    restored = True

    for file_path, backup_path in backups.items():
        with open(file_path, "rb") as current_file, open(backup_path, "rb") as backup_file:
            if current_file.read() != backup_file.read():
                restored = False
                print(f"원본과 다른 파일: {file_path} (백업: {backup_path})")

    if restored:
        os.remove(backup_manifest_path)

    result_counts = {}

    for mutant_result in mutant_results:
        result_counts[mutant_result["result"]] = result_counts.get(mutant_result["result"], 0) + 1

    summary = ", ".join(f"{key} {value}" for key, value in sorted(result_counts.items()))
    result_message = f"결과: 전체 {len(mutants)}개 중 {len(mutant_results)}개 실행"

    if summary:
        result_message += f", {summary}"

    print(result_message)
    print("원본 복원: " + ("성공" if restored else "실패"))

    if not restored:
        print("run_mutants.py --restore로 되돌린다.")

    # 테스트가 저장소에 쓴 파일은 테스트가 원래 만드는 것일 수 있어 되돌리지 않고 알리기만 한다.
    changed_files = sorted(list_git_working_tree_changes(working_directory) - changes_before_mutants)

    if changed_files:
        print("변이 대상이 아닌데 테스트 중에 바뀐 파일:")
        print("\n".join(f"  {changed_file}" for changed_file in changed_files))

    results_path = os.path.join(log_directory, "results.json")

    with open(results_path, "w", encoding="utf-8") as handle:
        json.dump(mutant_results, handle, ensure_ascii=False, indent=2)

    print(f"결과 파일: {results_path}")

    sys.exit(0 if restored and len(mutant_results) == len(mutants) else 1)


if __name__ == "__main__":
    main()
