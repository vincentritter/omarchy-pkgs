#!/usr/bin/env python3
"""Regression test suite for bin/sync-rebuilds."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import signal
import stat
import time
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "sync-rebuilds"


def load_module():
    loader = importlib.machinery.SourceFileLoader("sync_rebuilds", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


sr = load_module()


def make_db(out: Path, entries: list[tuple[str, str]], *, zstd: bool = True) -> None:
    with tempfile.TemporaryDirectory() as stage:
        stage_path = Path(stage)
        members: list[str] = []
        for name, version in entries:
            d = stage_path / f"{name}-{version}"
            d.mkdir()
            (d / "desc").write_text(
                f"%FILENAME%\n{name}-{version}-any.pkg.tar.zst\n\n%NAME%\n{name}\n\n%BASE%\n{name}\n\n%VERSION%\n{version}\n",
                encoding="utf-8",
            )
            members.append(f"{name}-{version}/desc")
        cmd = ["tar", "--zstd", "-cf", str(out), "-C", stage] if zstd else ["tar", "-cf", str(out), "-C", stage]
        cmd.extend(members or ["-T", "/dev/null"])
        subprocess.run(cmd, check=True, timeout=15)


class FixtureRepo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.pkgbuilds = root / "pkgbuilds"
        self.stub = root / "stub"
        self.pkgbuilds.mkdir()
        self.stub.mkdir()
        self._install_stubs()

    def _install_stubs(self) -> None:
        pacman = self.stub / "pacman"
        pacman.write_text(
            "#!/bin/bash\n"
            '[[ "${1:-}" == "-Si" ]] || exit 1\n'
            'pkg="$2"\n'
            f'ver=$(awk -v p="$pkg" \'$1 == p {{ print $2; exit }}\' "{self.stub}/pacman.versions")\n'
            '[[ -n "$ver" ]] || exit 1\n'
            'printf "Repository      : extra\\nName            : %s\\nVersion         : %s\\n" "$pkg" "$ver"\n',
            encoding="utf-8",
        )
        pacman.chmod(0o755)
        curl = self.stub / "curl"
        curl.write_text(
            "#!/bin/bash\n"
            'out=""\n'
            'while [[ $# -gt 0 ]]; do\n'
            '  case "$1" in\n'
            '    -o) out="$2"; shift 2 ;;\n'
            '    --max-time) shift 2 ;;\n'
            '    -*) shift ;;\n'
            '    *) url="$1"; shift ;;\n'
            '  esac\n'
            'done\n'
            'case "$url" in\n'
            '  */edge/x86_64/omarchy.db.tar.zst) src="omarchy-edge-x86_64.db.tar.zst" ;;\n'
            '  */stable/x86_64/omarchy.db.tar.zst) src="omarchy-stable-x86_64.db.tar.zst" ;;\n'
            '  */edge/aarch64/omarchy.db.tar.zst) src="omarchy-edge-aarch64.db.tar.zst" ;;\n'
            '  */stable/aarch64/omarchy.db.tar.zst) src="omarchy-stable-aarch64.db.tar.zst" ;;\n'
            '  */core/core.db) src="alarm-core.db" ;;\n'
            '  */extra/extra.db) src="alarm-extra.db" ;;\n'
            '  */alarm/alarm.db) src="alarm-alarm.db" ;;\n'
            '  */aur/aur.db) src="alarm-aur.db" ;;\n'
            '  *) exit 22 ;;\n'
            'esac\n'
            f'[[ -f "{self.stub}/$src" ]] || exit 22\n'
            f'cp "{self.stub}/$src" "$out"\n',
            encoding="utf-8",
        )
        curl.chmod(0o755)
        self.set_pacman({})
        self.set_alarm([])

    def set_pacman(self, versions: dict[str, str]) -> None:
        lines = [f"{k} {v}" for k, v in versions.items()]
        (self.stub / "pacman.versions").write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")

    def set_published(self, entries: list[tuple[str, str]] | None = None) -> None:
        items = entries or []
        for arch in ("x86_64", "aarch64"):
            for mirror in ("edge", "stable"):
                make_db(self.stub / f"omarchy-{mirror}-{arch}.db.tar.zst", items, zstd=True)

    def set_channel(self, mirror: str, arch: str, entries: list[tuple[str, str]]) -> None:
        make_db(self.stub / f"omarchy-{mirror}-{arch}.db.tar.zst", entries, zstd=True)

    def set_alarm(self, entries: list[tuple[str, str]]) -> None:
        for repo in ("core", "extra", "alarm", "aur"):
            make_db(self.stub / f"alarm-{repo}.db", entries if repo == "extra" else [], zstd=False)

    def add_package(
        self,
        name: str,
        pkgrel: str,
        metadata: dict | str,
        *,
        pkgver: str = "1.0",
        arches: str = "x86_64",
        extra_pkgbuild: str = "",
    ) -> Path:
        pkgdir = self.pkgbuilds / name
        (pkgdir / ".omarchy").mkdir(parents=True, exist_ok=True)
        (pkgdir / "PKGBUILD").write_text(
            f"pkgname={name}\npkgver={pkgver}\npkgrel={pkgrel}\narch=({arches})\n{extra_pkgbuild}",
            encoding="utf-8",
        )
        meta_text = metadata if isinstance(metadata, str) else json.dumps(metadata, indent=2) + "\n"
        (pkgdir / ".omarchy" / "package.json").write_text(meta_text, encoding="utf-8")
        return pkgdir

    def run(self, *args: str, ci_arches: str | None = "x86_64") -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.stub}:{env.get('PATH', '')}"
        env["SYNC_REBUILDS_PKGBUILDS_DIR"] = str(self.pkgbuilds)
        env["OMARCHY_PUBLISHED_BASE_URL"] = "http://stub.invalid/published"
        env["OMARCHY_ALARM_BASE_URL"] = "http://stub.invalid/alarm"
        if ci_arches is None:
            env.pop("CI_ARCHES", None)
        else:
            env["CI_ARCHES"] = ci_arches
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )


def pkgrel_of(pkgdir: Path) -> str:
    for line in (pkgdir / "PKGBUILD").read_text(encoding="utf-8").splitlines():
        if line.startswith("pkgrel="):
            return line.split("=", 1)[1]
    raise AssertionError("pkgrel not found")


class VersionAndHelperTests(unittest.TestCase):
    def test_version_and_pkgrel_helpers(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k != "CI_ARCHES"}
        paths_out = subprocess.check_output(
            ["bash", "-c", 'BUILD_ROOT="$1" source "$1/helpers/paths.sh" && printf "%s\n%s\n" "$VALID_ARCHES" "$CI_ARCHES"', "_", str(ROOT)],
            env=clean_env,
            text=True,
        ).splitlines()
        self.assertEqual(list(sr.VALID_ARCHES), paths_out[0].split())
        self.assertEqual(list(sr.DEFAULT_CI_ARCHES), paths_out[1].split())
        self.assertEqual(sr.version_pkgver("1:6.11.2-3"), "6.11.2")
        self.assertEqual(sr.version_normalized("0:2.0-1"), "2.0-1")
        self.assertEqual(sr.version_without_pkgrel("1:1.4.363.0-1"), "1:1.4.363.0")
        self.assertEqual(sr.version_without_pkgrel("0:1.4.363.0-1"), "1.4.363.0")
        self.assertEqual(sr.bump_pkgrel("2"), "3")
        self.assertEqual(sr.bump_pkgrel("1.9"), "1.10")
        self.assertIsNone(sr.bump_pkgrel("1.0.1"))
        self.assertIsNone(sr.bump_pkgrel("1a"))

    def test_env_defaults_tar_failure_and_locale(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"CI_ARCHES": "", "OMARCHY_PUBLISHED_BASE_URL": "", "OMARCHY_ALARM_BASE_URL": ""},
            clear=False,
        ):
            self.assertEqual(sr.get_ci_arches(), ["x86_64", "aarch64"])
            cache = sr.RepoCache(temp_dir=Path("/tmp"), ci_arches=["x86_64"])
            self.assertEqual(cache.published_base_url, "https://pkgs.omarchy.org")
            self.assertEqual(cache.alarm_base_url, "https://arm-mirror.omarchy.org/aarch64")

        with mock.patch.object(
            sr,
            "_run_cmd",
            return_value=SimpleNamespace(returncode=2, stdout="%NAME%\ndep-a\n%VERSION%\n1-1\n"),
        ):
            self.assertIsNone(sr.extract_db_entries(Path("/fake.db")))

        # Non-UTF-8 bytes in %DESC% must not abort extraction
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            (stage / "dep-a-2.0-1").mkdir(parents=True)
            (stage / "dep-a-2.0-1" / "desc").write_bytes(
                b"%FILENAME%\ndep-a-2.0-1.pkg.tar.zst\n\n%NAME%\ndep-a\n\n%DESC%\nbad\xffbyte\n\n%VERSION%\n2.0-1\n"
            )
            db = Path(tmp) / "latin1.db.tar.zst"
            subprocess.run(["tar", "--zstd", "-cf", str(db), "-C", str(stage), "dep-a-2.0-1/desc"], check=True, timeout=15)
            self.assertEqual(sr.extract_db_entries(db), [("dep-a", "", "2.0-1")])

        with mock.patch.object(
            sr,
            "_run_cmd",
            return_value=subprocess.CompletedProcess(
                ["pacman", "-Si", "dep-a"], 0, "Repository : extra\nVersion : 2.0-1\n", ""
            ),
        ) as mock_pac:
            self.assertEqual(sr.RepoCache(temp_dir=Path("/tmp"), ci_arches=["x86_64"]).native_repo_version("dep-a"), "2.0-1")
            self.assertEqual(mock_pac.call_args.kwargs["env"]["LC_ALL"], "C")

    def test_carch_branch_and_carried_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkgdir = Path(tmp) / "t-carch"
            pkgdir.mkdir()
            (pkgdir / "PKGBUILD").write_text(
                "pkgname=t-carch\n"
                'case "$CARCH" in x86_64) pkgver=1.0 ;; aarch64) pkgver=2.0 ;; *) return 1 ;; esac\n'
                "pkgrel=3\narch=(x86_64 aarch64)\n",
                encoding="utf-8",
            )
            self.assertEqual(sr.read_pkgbuild_fields(pkgdir, "x86_64").pkgver, "1.0")
            self.assertEqual(sr.read_pkgbuild_fields(pkgdir, "aarch64").pkgver, "2.0")
            self.assertIsNone(sr.read_pkgbuild_fields(pkgdir, "armv7h"))

            ep = Path(tmp) / "t-ep"
            ep.mkdir()
            (ep / "PKGBUILD").write_text("pkgname=t-ep\npkgver=0.15.1\npkgrel=1.1\nepoch=0\narch=(aarch64)\n", encoding="utf-8")
            self.assertEqual(sr.format_carried_version(sr.read_pkgbuild_fields(ep, "aarch64")), "0.15.1-1.1")
            (ep / "PKGBUILD").write_text("pkgname=t-ep\npkgver=0.15.1\npkgrel=1.1\nepoch=2\narch=(aarch64)\n", encoding="utf-8")
            self.assertEqual(sr.format_carried_version(sr.read_pkgbuild_fields(ep, "aarch64")), "2:0.15.1-1.1")

    def test_rewrite_pkgrel_requires_single_assignment(self) -> None:
        self.assertEqual(sr.rewrite_pkgrel_text("pkgname=a\npkgrel=1\n", "2"), "pkgname=a\npkgrel=2\n")
        with self.assertRaises(sr.SyncError):
            sr.rewrite_pkgrel_text("pkgname=a\n", "2")
        with self.assertRaises(sr.SyncError):
            sr.rewrite_pkgrel_text("pkgrel=1\npkgrel=2\n", "3")


class RewritePinsUnitTests(unittest.TestCase):
    def test_plus_and_dot_package_names(self) -> None:
        pkg = (
            "depends=('libstdc++=14.1.0' \"g++=14.1.0\" gtkmm-4.0=4.14.0)\n"
            "depends+=('libstdc++=14.1.0-1' 'libstdc++-static=14.1.0' 'gtkmm-4X0=4.14.0')\n"
        )
        out = sr.rewrite_pins_text(
            pkg,
            {"x86_64": {"libstdc++": "15.2.1-3", "g++": "15.2.1-3", "gtkmm-4.0": "4.18.0-1"}},
        )
        self.assertIn("'libstdc++=15.2.1'", out)
        self.assertIn('"g++=15.2.1"', out)
        self.assertIn("gtkmm-4.0=4.18.0", out)
        self.assertIn("'libstdc++=15.2.1-3'", out)
        self.assertIn("'libstdc++-static=14.1.0'", out)
        self.assertIn("'gtkmm-4X0=4.14.0'", out)

    def test_epochs_pkgrel_and_tilde(self) -> None:
        pkg = (
            "depends=('glslang=1:1.3.0' 'glslang=1:1.3.0-2' 'foo=1.0~rc1' 'bar=1.0-1')\n"
            "depends_x86_64+=('bar=1.0')\n"
        )
        out = sr.rewrite_pins_text(
            pkg,
            {"x86_64": {"glslang": "1:1.4.363.0-5", "foo": "2:2.0~beta1-1", "bar": "0:3.0-2"}},
        )
        self.assertEqual(
            out,
            "depends=('glslang=1:1.4.363.0' 'glslang=1:1.4.363.0-5' 'foo=2:2.0~beta1' 'bar=3.0-2')\n"
            "depends_x86_64+=('bar=3.0')\n",
        )

    def test_multiline_indented_comments_and_heredocs(self) -> None:
        pkg = (
            "depends=(\n"
            "  'dep-a=1.0' # keep ) inside comment\n"
            '  "dep-b=1.0-1"\n'
            ")\n"
            "optdepends=('dep-a=1.0: untouched')\n"
            "makedepends=('dep-a=1.0')\n"
            "depends=(${_dep#prefix})\n"
            "optdepends+=('dep-a=1.0: still untouched')\n"
            "package() {\n"
            "  cat <<'EOF'\n"
            "depends=('dep-a=1.0')\n"
            "EOF\n"
            "  depends+=('dep-a=1.0')\n"
            "}\n"
        )
        out = sr.rewrite_pins_text(pkg, {"x86_64": {"dep-a": "2.0-4", "dep-b": "3.0-2"}})
        self.assertIn("  'dep-a=2.0' # keep ) inside comment\n", out)
        self.assertIn('  "dep-b=3.0-2"\n', out)
        self.assertIn("optdepends=('dep-a=1.0: untouched')\n", out)
        self.assertIn("optdepends+=('dep-a=1.0: still untouched')\n", out)
        self.assertIn("makedepends=('dep-a=1.0')\n", out)
        self.assertIn("cat <<'EOF'\ndepends=('dep-a=1.0')\nEOF\n", out)
        self.assertIn("  depends+=('dep-a=2.0')\n", out)

        # Multiline strings, heredoc edge cases, arithmetic shifts, ANSI-C quotes, and single-line $(...) stay balanced
        quoted_and_shift = (
            'msg="example line\n'
            "depends=('dep-a=1.0')\n"
            '"\n'
            "msg2='single-quoted\n"
            "depends=('dep-a=1.0')\n"
            "'\n"
            "cat <<42\n"
            "depends=('dep-a=1.0')\n"
            "42\n"
            "cat <<!\n"
            "depends=('dep-a=1.0')\n"
            "!\n"
            "cat <<E'OF'\n"
            "depends=('dep-a=1.0')\n"
            "EOF\n"
            "cat <<''\n"
            "depends=('dep-a=1.0')\n"
            "\n"
            'cat <<""\n'
            "depends=('dep-a=1.0')\n"
            "\n"
            "cat <<EOF # comment ending in \\\n"
            "depends=('dep-a=1.0')\n"
            "EOF\n"
            "cat <<EOF 'a\n"
            "EOF\n"
            "'\n"
            "depends=('dep-a=1.0')\n"
            "EOF\n"
            "cat <<EOF\n"
            "x\fEOF\n"
            "depends=('dep-a=1.0')\n"
            "EOF\n"
            "cat <<EOF\n"
            "line1 \\\n"
            "EOF\n"
            "depends=('dep-a=1.0')\n"
            "E\\\n"
            "OF\n"
            "cat $(true)#x <<EOF\n"
            "depends=('dep-a=1.0')\n"
            "EOF\n"
            ": <<EOF word\\ #suffix\\\n"
            "EOF\n"
            "depends=('dep-a=1.0')\n"
            "EOF\n"
            'x="${foo/ #/}"\n'
            ": \\\n"
            "# it's a comment <<EOF\n"
            "cat <<EOF\n"
            "it's\n"
            "depends=('dep-a=1.0')\n"
            "EOF\n"
            "depends=('foo'#bar)\n"
            "true <<FIRST \\\n"
            "<<SECOND\n"
            "SECOND\n"
            "depends=('dep-a=1.0')\n"
            "FIRST\n"
            "depends=('dep-a=1.0')\n"
            "SECOND\n"
            "(( x = 1 << shift ))\n"
            "(( y = (a + (b)) << 3 ))\n"
            "z=$(( ((a + 1) * 2) + b ))\n"
            "ansic=$'it\\'s fine'\n"
            'nested="$(sed \'s/"//\' f)"\n'
            'word="$(printf \'%s\' case )"\n'
            "[[($x == y)]]\n"
            "capture \\<<<'EOF'\n"
            "depends=('dep-a=1.0')\n"
            "EOF\n"
            'case "$CARCH" in\n'
            "  x86_64)\n"
            "    depends_x86_64=('dep-a=1.0')\n"
            "    ;;\n"
            "esac\n"
            "depends=('dep-a=1.0')\n"
        )
        out2 = sr.rewrite_pins_text(quoted_and_shift, {"x86_64": {"dep-a": "2.0-1"}})
        expected2 = (
            quoted_and_shift[:-len("    depends_x86_64=('dep-a=1.0')\n    ;;\nesac\ndepends=('dep-a=1.0')\n")]
            + "    depends_x86_64=('dep-a=2.0')\n    ;;\nesac\ndepends=('dep-a=2.0')\n"
        )
        self.assertEqual(out2, expected2)

        # Exotic or ambiguous shell constructs fail closed when literal trigger pins are present
        for unsupported in (
            "cat <<$'E\\x4fF'\ndepends=('dep-a=1.0')\nEOF\n",
            'cat <<$"EOF"\ndepends=(\'dep-a=1.0\')\nEOF\n',
            "((cmd); cmd2)\ndepends=('dep-a=1.0')\n",
            "depends_x86_64=( $(case x in x) printf 'dep-a=1.0' ;; esac) 'dep-a=1.0' )\n",
            'msg="$(case x in\nx)\ndepends=(\'dep-a=1.0\')\n;;\nesac\n)"\ndepends=(\'dep-a=1.0\')\n',
            "msg=`echo hi\ndepends=('dep-a=1.0')\n`\ndepends=('dep-a=1.0')\n",
            "msg=$(case x in # pick\nx)\ndepends=('dep-a=1.0')\n;;\nesac\n)\ndepends=('dep-a=1.0')\n",
            "msg=$(case x in x)\ndepends=('dep-a=1.0')\n;; esac)\ndepends=('dep-a=1.0')\n",
            "msg=${unset:-\ndepends=('dep-a=1.0')\n}\ndepends=('dep-a=1.0')\n",
            "depends=(`printf '%s' dep-a=1.0 `)\n",
            "depends=(\n  'lib'\\\n\\\ndep-a=1.0\n)\n",
            "depends=('lib'\\ dep-a=1.0)\n",
            'depends=("$(printf \'%s\' "x dep-a=1.0 y")")\n',
            "cat <<'E'\\\nOF\nE\\\ndepends=('dep-a=1.0')\nEOF\n",
            'cat "${x:-it\'s}" <<EOF "${y:-it\'s}"\ndepends=(\'dep-a=1.0\')\nEOF\n',
            "cat <\\\n<'EOF'\ndepends=('dep-a=1.0')\nEOF\ndepends=('dep-a=1.0')\n",
            'cat <<"E\\\nOF"\ndepends=(\'dep-a=1.0\')\nEOF\ndepends=(\'dep-a=1.0\')\n',
            'depends=("$( : \')\' "x dep-a=1.0 y"; printf \'%s\' glibc)" \'dep-a=1.0\')\n',
            'depends=("$(printf \'%s)\' "x dep-a=1.0 y")")\n',
            'depends=("$( (printf \'%s\') "x dep-a=1.0 y")")\n',
            'depends=("${x/\'}\'/ " dep-a=1.0 "}")\n',
            "depends=(${_raw/ dep-a=1.0 / })\n",
            "depends=(${x/ #/} 'dep-a=1.0')\n",
            "msg=$(if true; then case x in x)\ndepends=('dep-a=1.0')\n;; esac; fi)\ndepends=('dep-a=1.0')\n",
            'msg="$(if :; then case x in x) printf \'%s\' "\ndepends=(\'dep-a=1.0\')\n" ;; esac; fi)"\ndepends=(\'dep-a=1.0\')\n',
            "msg=$( (case x in x)\ndepends=('dep-a=1.0')\n;; esac) )\ndepends=('dep-a=1.0')\n",
            'msg="$(case y in(x) :;; y) printf \'%s\' "\ndepends=(\'dep-a=1.0\')\n" ;; esac)"\ndepends=(\'dep-a=1.0\')\n',
            "make\\\ndepends=('dep-a=1.0')\n",
            "msg=$\\\n'it\\'s\ndepends=(dep-a=1.0)\n' # '\n",
            "depends=($'a\\' dep-a=1.0 ' # it's\n)\n",
            'depends=("${ echo a}; printf \'%s\' " dep-a=1.0 "; }")\n',
            "x=${ echo a}; depends=('dep-a=1.0')\n",
            "capture <<$(printf EOF)\n$\ndepends=('dep-a=1.0')\n$(printf EOF)\n",
            'msg="$\\\n(printf \'%s\' "\ndepends=(\'dep-a=1.0\')\n")"\ndepends=(\'dep-a=1.0\')\n',
            'msg="$(if (true) then case x in x) printf \'%s\' "\ndepends=(\'dep-a=1.0\')\n" ;; esac; fi)"\ndepends=(\'dep-a=1.0\')\n',
            'msg="$(time -p case x in x) printf \'%s\' "\ndepends=(\'dep-a=1.0\')\n" ;; esac)"\ndepends=(\'dep-a=1.0\')\n',
            'msg="$(f() { case x in x) printf \'%s\' "\ndepends=(\'dep-a=1.0\')\n" ;; esac; })"\ndepends=(\'dep-a=1.0\')\n',
            "cat <<$[1 + 2]\n$[1\ndepends=('dep-a=1.0')\n$[1 + 2]\n",
            'word2="$(printf \'%s \' case in)"\ndepends=(\'dep-a=1.0\')\n',
            'msg="$(f(){ case x in x) printf \'%s\' "\ndepends=(\'dep-a=1.0\')\n" ;; esac; }; f)"\ndepends=(\'dep-a=1.0\')\n',
            'msg="$(if (true)then case x in x) printf \'%s\' "\ndepends=(\'dep-a=1.0\')\n" ;; esac; fi)"\ndepends=(\'dep-a=1.0\')\n',
            'msg="$(if { true; } then case x in x) printf \'%s\' "\ndepends=(\'dep-a=1.0\')\n" ;; esac; fi)"\ndepends=(\'dep-a=1.0\')\n',
            'msg="$(for a do case x in x) printf \'%s\' "\ndepends=(\'dep-a=1.0\')\n" ;; esac; done)"\ndepends=(\'dep-a=1.0\')\n',
            'msg="$(if ((1)) then case x in x) printf \'%s\' "\ndepends=(\'dep-a=1.0\')\n" ;; esac; fi)"\ndepends=(\'dep-a=1.0\')\n',
            "msg=$( (true)#)\ndepends=('dep-a=1.0')\n)\ndepends=('dep-a=1.0')\n",
            "cat <(true)#x <<EOF\ndepends=('dep-a=1.0')\nEOF\n",
            "[[ $expected == @(\ndepends=(dep-a=1.0)\n) ]]\ndepends=('dep-a=1.0')\n",
            "cat - [[ <<EOF ]]\ndepends=(dep-a=1.0)\nEOF\n",
            "[[ -n $x && # ]]\n$y == @(\ndepends=(dep-a=1.0)\n) ]]\ndepends=('dep-a=1.0')\n",
            "[[ $x != \\ ]] && $y == @(\ndepends=(dep-a=1.0)\n) ]]\ndepends=('dep-a=1.0')\n",
            "[[ $x == @( ]] |\ndepends=(dep-a=1.0)\n) ]]\ndepends=('dep-a=1.0')\n",
            "[[($y == @(\ndepends=(dep-a=1.0)\n)) ]]\ndepends=('dep-a=1.0')\n",
            'cat - "$(echo [[ )" <<EOF " ]] )"\ndepends=(dep-a=1.0)\nEOF\n',
            "((echo a); cat <<EOF)\n))\ndepends=(dep-a=1.0)\nEOF\n",
            "[[ $[ a[0 ]] == @(\ndepends=(dep-a=1.0)\n) ]]\ndepends=('dep-a=1.0')\n",
            "[\\\n[ $x == @(\ndepends=(dep-a=1.0)\n) ]]\ndepends=('dep-a=1.0')\n",
            "[[ $x == @(a)]] && $y == @(\ndepends=(dep-a=1.0)\n) ]]\ndepends=('dep-a=1.0')\n",
            "[[ $x =~ (a)]] && $y == @(\ndepends=(dep-a=1.0)\n) ]]\ndepends=('dep-a=1.0')\n",
        ):
            with self.assertRaises(sr.SyncError, msg=unsupported):
                sr.rewrite_pins_text(unsupported, {"x86_64": {"dep-a": "2.0-1"}})

        # Recipes without literal trigger pins short-circuit untouched even with exotic shell constructs
        no_pin = "((cmd); cmd2)\n[[ $v =~ ^((a|b)c)$ ]]\ndepends=('dep-a')\n"
        self.assertEqual(sr.rewrite_pins_text(no_pin, {"x86_64": {"dep-a": "2.0-1"}}), no_pin)

    def test_shared_depends_conflict_and_partial_arch_coverage(self) -> None:
        pkg = "depends=('dep-a=1.0')\n"
        self.assertEqual(
            sr.rewrite_pins_text(pkg, {"x86_64": {"dep-a": "2.0-1"}, "aarch64": {"dep-a": "2.0-2"}}),
            "depends=('dep-a=2.0')\n",
        )
        with self.assertRaises(sr.SyncError):
            sr.rewrite_pins_text("depends=('dep-a=1.0-1')\n", {"x86_64": {"dep-a": "2.0-1"}, "aarch64": {"dep-a": "2.0-2"}})
        with self.assertRaises(sr.SyncError):
            sr.rewrite_pins_text(pkg, {"x86_64": {"dep-a": "2.0-1"}, "aarch64": {"dep-a": "1.0-1"}})
        with self.assertRaises(sr.SyncError):
            sr.rewrite_pins_text(pkg, {"x86_64": {"dep-a": "2.0-1"}}, missing_arch="aarch64")


class TransactionalRollbackTests(unittest.TestCase):
    def test_rollback_on_metadata_failure_and_sigterm_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkgdir = Path(tmp) / "t-rb"
            (pkgdir / ".omarchy").mkdir(parents=True)
            orig_pkg = "pkgname=t-rb\npkgver=1\npkgrel=1\narch=(x86_64)\ndepends=('dep-a=1.0')\n"
            orig_meta = {"source": "local", "rebuild_on": ["dep-a"], "rebuilt_against": {"x86_64": {"dep-a": "1.0-1"}}}
            (pkgdir / "PKGBUILD").write_text(orig_pkg, encoding="utf-8")
            (pkgdir / "PKGBUILD").chmod(0o644)
            (pkgdir / ".omarchy/package.json").write_text(json.dumps(orig_meta, indent=2) + "\n", encoding="utf-8")

            real_replace = os.replace
            calls = 0
            masks_during_replace: list[set[int]] = []

            def fail_second(src: os.PathLike, dst: os.PathLike) -> None:
                nonlocal calls
                calls += 1
                masks_during_replace.append(set(signal.pthread_sigmask(signal.SIG_BLOCK, set())))
                if calls == 2:
                    raise OSError("simulated EIO")
                real_replace(src, dst)

            before_mask = set(signal.pthread_sigmask(signal.SIG_BLOCK, set()))
            with mock.patch.object(sr.os, "replace", side_effect=fail_second):
                with self.assertRaises(OSError):
                    sr.apply_package_update(
                        pkgdir, orig_meta, {"x86_64": {"dep-a": "1.0-1"}}, "2", {"x86_64": {"dep-a": "2.0-1"}}, ""
                    )

            # Both commit renames AND the rollback rename ran with SIGTERM and SIGINT blocked in the kernel
            self.assertEqual(len(masks_during_replace), 3)
            for mask in masks_during_replace:
                self.assertTrue({signal.SIGTERM, signal.SIGINT} <= mask)
            self.assertEqual(set(signal.pthread_sigmask(signal.SIG_BLOCK, set())), before_mask)

            self.assertEqual((pkgdir / "PKGBUILD").read_text(encoding="utf-8"), orig_pkg)
            self.assertEqual(json.loads((pkgdir / ".omarchy/package.json").read_text(encoding="utf-8")), orig_meta)
            self.assertEqual(stat.S_IMODE((pkgdir / "PKGBUILD").stat().st_mode), 0o644)
            self.assertEqual([p.name for p in pkgdir.iterdir() if p.name.startswith(".PKGBUILD.")], [])
            self.assertEqual([p.name for p in (pkgdir / ".omarchy").iterdir() if p.name.startswith(".package.json.")], [])

    def test_stale_pins_rejected_while_build_time_package_pin_allowed(self) -> None:
        for orig in (
            "pkgname=t-stale\npkgver=1\npkgrel=1\narch=(x86_64)\n_pin=1.0\ndepends=(\"dep-a=$_pin\")\n",
            "pkgname=(t-stale t-extra)\npkgver=1\npkgrel=1\narch=(x86_64)\n_pin=1.0\npackage_t-stale() {\n  depends=(\"dep-a=$_pin\")\n}\n",
        ):
            with tempfile.TemporaryDirectory() as tmp:
                pkgdir = Path(tmp) / "t-stale"
                (pkgdir / ".omarchy").mkdir(parents=True)
                (pkgdir / "PKGBUILD").write_text(orig, encoding="utf-8")
                (pkgdir / ".omarchy/package.json").write_text(
                    json.dumps({"source": "local", "rebuild_on": ["dep-a"]}) + "\n", encoding="utf-8"
                )
                with self.assertRaisesRegex(sr.SyncError, "Effective", msg=orig):
                    sr.apply_package_update(
                        pkgdir,
                        {"source": "local", "rebuild_on": ["dep-a"]},
                        {"x86_64": {"dep-a": "1.0-1"}},
                        "2",
                        {"x86_64": {"dep-a": "2.0-1"}},
                        "",
                    )
                self.assertEqual((pkgdir / "PKGBUILD").read_text(encoding="utf-8"), orig)

        # Build-time pin populated via local variable inside package() emits empty `dep-a=` in SRCINFO and is allowed
        with tempfile.TemporaryDirectory() as tmp:
            pkgdir = Path(tmp) / "t-buildpin"
            (pkgdir / ".omarchy").mkdir(parents=True)
            orig = (
                "pkgname=t-buildpin\npkgver=1\npkgrel=1\narch=(x86_64)\ndepends=('dep-a' 'glibc')\n"
                "package() {\n"
                "  local built_against\n"
                "  built_against=$(pacman -Q dep-a) || return 1\n"
                '  depends=("dep-a=${built_against#* }" "${depends[@]:1}")\n'
                "}\n"
            )
            (pkgdir / "PKGBUILD").write_text(orig, encoding="utf-8")
            (pkgdir / ".omarchy/package.json").write_text(
                json.dumps({"source": "local", "rebuild_on": ["dep-a"]}) + "\n", encoding="utf-8"
            )
            sr.apply_package_update(
                pkgdir,
                {"source": "local", "rebuild_on": ["dep-a"]},
                {"x86_64": {"dep-a": "1.0-1"}},
                "2",
                {"x86_64": {"dep-a": "2.0-1"}},
                "",
            )
            self.assertIn("pkgrel=2\n", (pkgdir / "PKGBUILD").read_text(encoding="utf-8"))

    def test_srcinfo_backstop_allows_pkgrel_deps_and_rejects_unexpected_metadata_changes(self) -> None:
        # Split package referencing $pkgrel (like omarchy-mlx) bumps cleanly
        with tempfile.TemporaryDirectory() as tmp:
            pkgdir = Path(tmp) / "t-splitrel"
            (pkgdir / ".omarchy").mkdir(parents=True)
            orig = (
                "pkgbase=t-splitrel\npkgname=(t-splitrel t-splitrel-sub)\n"
                "pkgver=0.7.40\npkgrel=3\narch=(x86_64)\ndepends=('llvm')\n"
                'package_t-splitrel-sub() {\n  depends=("t-splitrel=$pkgver-$pkgrel" "llvm=19.1.0")\n}\n'
            )
            (pkgdir / "PKGBUILD").write_text(orig, encoding="utf-8")
            (pkgdir / ".omarchy/package.json").write_text(
                json.dumps({"source": "local", "rebuild_on": ["llvm"]}) + "\n", encoding="utf-8"
            )
            sr.apply_package_update(
                pkgdir,
                {"source": "local", "rebuild_on": ["llvm"]},
                {"x86_64": {"llvm": "19.1.0-1"}},
                "4",
                {"x86_64": {"llvm": "20.1.0-1"}},
                "",
            )
            updated = (pkgdir / "PKGBUILD").read_text(encoding="utf-8")
            self.assertIn("pkgrel=4\n", updated)
            self.assertIn('"llvm=20.1.0"', updated)
            self.assertEqual([p.name for p in pkgdir.iterdir() if p.name.startswith(".PKGBUILD.")], [])

        # Unintended metadata changes (unrelated makedepends edit, trigger swap, or pin erasure) are rejected
        base_pkg = (
            "pkgname=t-guard\npkgver=1.0\npkgrel=1\narch=(x86_64)\n"
            "depends=('dep-1=1.0')\nmakedepends=('other=1.0')\n"
        )
        for bad_mut in (
            lambda text: text.replace("other=1.0", "other=2.0"),
            lambda text: text.replace("dep-1=1.0", "dep-2=2.0"),
            lambda text: text.replace("dep-1=1.0", "dep-1="),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                pkgdir = Path(tmp) / "t-guard"
                (pkgdir / ".omarchy").mkdir(parents=True)
                (pkgdir / "PKGBUILD").write_text(base_pkg, encoding="utf-8")
                (pkgdir / ".omarchy/package.json").write_text(
                    json.dumps({"source": "local", "rebuild_on": ["dep-1", "dep-2"]}) + "\n", encoding="utf-8"
                )
                with mock.patch.object(sr, "rewrite_pins_text", side_effect=lambda t, *a, **kw: bad_mut(t)):
                    with self.assertRaisesRegex(sr.SyncError, "unexpectedly changed"):
                        sr.apply_package_update(
                            pkgdir,
                            {"source": "local", "rebuild_on": ["dep-1", "dep-2"]},
                            {"x86_64": {"dep-1": "1.0-1", "dep-2": "1.0-1"}},
                            "2",
                            {"x86_64": {"dep-1": "2.0-1", "dep-2": "2.0-1"}},
                            "",
                        )
                self.assertEqual((pkgdir / "PKGBUILD").read_text(encoding="utf-8"), base_pkg)
                self.assertEqual([p.name for p in pkgdir.iterdir() if p.name.startswith(".PKGBUILD.")], [])

        # Shared makedepends pinned to the wrong architecture's version is rejected
        with tempfile.TemporaryDirectory() as tmp:
            pkgdir = Path(tmp) / "t-xarch-mk"
            (pkgdir / ".omarchy").mkdir(parents=True)
            orig = (
                "pkgname=t-xarch-mk\npkgver=1.0\npkgrel=1\narch=(x86_64 aarch64)\n"
                "depends_x86_64=('dep-a=1.0')\ndepends_aarch64=('dep-a=1.0')\n"
                'makedepends=("${depends_x86_64[@]}")\n'
            )
            (pkgdir / "PKGBUILD").write_text(orig, encoding="utf-8")
            (pkgdir / ".omarchy/package.json").write_text(
                json.dumps({"source": "local", "rebuild_on": ["dep-a"]}) + "\n", encoding="utf-8"
            )
            for current_arg in (
                {"x86_64": {"dep-a": "2.0-1"}, "aarch64": {"dep-a": "3.0-1"}},
                {"x86_64": {"dep-a": "2.0-1"}},
            ):
                with self.assertRaisesRegex(sr.SyncError, "unexpectedly changed"):
                    sr.apply_package_update(
                        pkgdir,
                        {"source": "local", "rebuild_on": ["dep-a"]},
                        {"x86_64": {"dep-a": "1.0-1"}, "aarch64": {"dep-a": "1.0-1"}},
                        "2",
                        current_arg,
                        "",
                    )
                self.assertEqual((pkgdir / "PKGBUILD").read_text(encoding="utf-8"), orig)

        # CARCH-guarded makedepends on an omitted supported architecture is caught during partial-arch runs
        with tempfile.TemporaryDirectory() as tmp:
            pkgdir = Path(tmp) / "t-xarch-carch"
            (pkgdir / ".omarchy").mkdir(parents=True)
            orig = (
                "pkgname=t-xarch-carch\npkgver=1.0\npkgrel=1\narch=(x86_64 aarch64)\n"
                "depends_x86_64=('dep-a=1.0')\ndepends_aarch64=('dep-a=1.0')\n"
                'if [[ $CARCH == aarch64 ]]; then\n  makedepends=("${depends_x86_64[@]}")\nfi\n'
            )
            (pkgdir / "PKGBUILD").write_text(orig, encoding="utf-8")
            (pkgdir / ".omarchy/package.json").write_text(
                json.dumps({"source": "local", "rebuild_on": ["dep-a"]}) + "\n", encoding="utf-8"
            )
            with self.assertRaisesRegex(sr.SyncError, "unexpectedly changed aarch64 metadata"):
                sr.apply_package_update(
                    pkgdir,
                    {"source": "local", "rebuild_on": ["dep-a"]},
                    {"x86_64": {"dep-a": "1.0-1"}, "aarch64": {"dep-a": "1.0-1"}},
                    "2",
                    {"x86_64": {"dep-a": "2.0-1"}},
                    "",
                )
            self.assertEqual((pkgdir / "PKGBUILD").read_text(encoding="utf-8"), orig)

        # Partial-arch bump producing an invalid pkgrel on an omitted supported architecture is rejected
        with tempfile.TemporaryDirectory() as tmp:
            pkgdir = Path(tmp) / "t-xarch-rel"
            (pkgdir / ".omarchy").mkdir(parents=True)
            orig = (
                "pkgname=t-xarch-rel\npkgver=1.0\npkgrel=1\narch=(x86_64 aarch64)\ndepends=('dep-a')\n"
                'if [[ $CARCH == aarch64 ]]; then pkgrel+=.1; fi\n'
            )
            (pkgdir / "PKGBUILD").write_text(orig, encoding="utf-8")
            (pkgdir / ".omarchy/package.json").write_text(
                json.dumps({"source": "aur", "rebuild_on": ["dep-a"]}) + "\n", encoding="utf-8"
            )
            with self.assertRaisesRegex(sr.SyncError, "aarch64 pkgrel=1.1.1"):
                sr.apply_package_update(
                    pkgdir,
                    {"source": "aur", "rebuild_on": ["dep-a"]},
                    {"x86_64": {"dep-a": "1.0-1"}},
                    "1.1",
                    {"x86_64": {"dep-a": "2.0-1"}},
                    "1",
                )
            self.assertEqual((pkgdir / "PKGBUILD").read_text(encoding="utf-8"), orig)

    def test_interrupt_kills_detached_child_process_group(self) -> None:
        killed: list[tuple[int, int]] = []
        real_popen = sr.subprocess.Popen
        real_killpg = sr.os.killpg

        def spy_killpg(pgid: int, sig: int) -> None:
            killed.append((pgid, sig))
            real_killpg(pgid, sig)

        popen_masks: list[set[int]] = []

        def interrupting_popen(*args, **kwargs):
            popen_masks.append(set(signal.pthread_sigmask(signal.SIG_BLOCK, set())))
            proc = real_popen(*args, **kwargs)
            proc.communicate = mock.Mock(side_effect=SystemExit(143))
            return proc

        before_mask = set(signal.pthread_sigmask(signal.SIG_BLOCK, set()))
        with mock.patch.object(sr.subprocess, "Popen", side_effect=interrupting_popen), mock.patch.object(
            sr.os, "killpg", side_effect=spy_killpg
        ):
            with self.assertRaises(SystemExit) as ctx:
                sr._run_cmd([sys.executable, "-c", "import time; time.sleep(0.15)"])
        self.assertEqual(ctx.exception.code, 143)
        self.assertEqual(len(popen_masks), 1)
        self.assertTrue({signal.SIGTERM, signal.SIGINT} <= popen_masks[0])
        self.assertEqual(set(signal.pthread_sigmask(signal.SIG_BLOCK, set())), before_mask)
        self.assertEqual(len(killed), 1)
        self.assertEqual(killed[0][1], signal.SIGKILL)

        # Spawned child process must NOT inherit blocked SIGTERM/SIGINT from _run_cmd's launch guard
        child_proc = sr._run_cmd(
            [sys.executable, "-c", "import signal; print(sorted(int(s) for s in signal.pthread_sigmask(signal.SIG_BLOCK, set())))"]
        )
        self.assertIsNotNone(child_proc)
        assert child_proc is not None
        self.assertEqual(child_proc.returncode, 0)
        child_blocked = set(json.loads(child_proc.stdout.strip()))
        self.assertNotIn(int(signal.SIGTERM), child_blocked)
        self.assertNotIn(int(signal.SIGINT), child_blocked)


class EndToEndCLITests(unittest.TestCase):
    def test_noop_partial_record_pins_aur_and_sibling_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = FixtureRepo(Path(tmp))
            p_noop = repo.add_package(
                "t-noop",
                "2",
                {"source": "local", "rebuild_on": ["libstdc++"], "rebuilt_against": {"x86_64": {"libstdc++": "1:15.2.1-3"}}},
            )
            p_partial = repo.add_package(
                "t-partial",
                "1",
                {
                    "source": "local",
                    "rebuild_on": ["libstdc++", "dep-b"],
                    "rebuilt_against": {"x86_64": {"libstdc++": "1:15.2.1-3"}},
                },
            )
            p_pins = repo.add_package(
                "t-pins",
                "1",
                {"source": "local", "rebuild_on": ["libstdc++"], "rebuilt_against": {"libstdc++": "14.1.0-1"}},
                extra_pkgbuild="depends=('libstdc++=14.1.0')\ndepends_x86_64+=('libstdc++=14.1.0-1')\ndepends_aarch64=('libstdc++=14.1.0')\n",
            )
            p_aur = repo.add_package(
                "t-aur",
                "3",
                {"source": "aur", "rebuild_on": ["libstdc++"], "rebuilt_against": {"libstdc++": "14.1.0-1"}},
            )
            p_helper = repo.add_package(
                "t-helper",
                "1",
                {"source": "local", "rebuild_on": ["libstdc++"], "rebuilt_against": {"libstdc++": "14.1.0-1"}},
                extra_pkgbuild='source "$(dirname "${BASH_SOURCE[0]}")/h.sh"\ndepends=(\'libstdc++=14.1.0\')\n',
            )
            (p_helper / "h.sh").write_text("_ok=1\n", encoding="utf-8")
            repo.add_package("t-broken", "1", '{"source":"local","rebuild_on":["libstdc++"')
            repo.add_package("t-bad-list", "1", {"source": "local", "rebuild_on": False})
            repo.set_pacman({"libstdc++": "1:15.2.1-3", "dep-b": "2.0-1"})
            repo.set_published()

            res = repo.run()
            self.assertEqual(res.returncode, 1)
            self.assertEqual(pkgrel_of(p_noop), "2")
            self.assertEqual(pkgrel_of(p_partial), "2")
            self.assertEqual(pkgrel_of(p_pins), "2")
            self.assertIn("depends=('libstdc++=1:15.2.1')", (p_pins / "PKGBUILD").read_text())
            self.assertIn("depends_x86_64+=('libstdc++=1:15.2.1-3')", (p_pins / "PKGBUILD").read_text())
            self.assertIn("depends_aarch64=('libstdc++=14.1.0')", (p_pins / "PKGBUILD").read_text())
            self.assertEqual(pkgrel_of(p_aur), "3.1")
            self.assertEqual(json.loads((p_aur / ".omarchy/package.json").read_text())["pkgrel"]["suffix"], 1)
            self.assertEqual(pkgrel_of(p_helper), "2")

            # Second run on already-bumped packages is a clean no-op
            second = repo.run("t-pins", "t-partial", "t-noop")
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(pkgrel_of(p_pins), "2")
            self.assertEqual(pkgrel_of(p_partial), "2")
            self.assertEqual(pkgrel_of(p_noop), "2")

    def test_published_floor_arch_order_isolation_and_differing_pkgrel(self) -> None:
        for order in ("x86_64 aarch64", "aarch64 x86_64"):
            with tempfile.TemporaryDirectory() as tmp:
                repo = FixtureRepo(Path(tmp))
                p_diff = repo.add_package(
                    "t-diffrel",
                    "1",
                    {"source": "local", "rebuild_on": ["dep-a"]},
                    arches="x86_64 aarch64",
                    extra_pkgbuild='if [[ $CARCH == aarch64 ]]; then pkgrel=2; fi\n',
                )
                p_floor = repo.add_package(
                    "t-floor", "1", {"source": "local", "rebuild_on": ["dep-a"]}, pkgver="1.0"
                )
                p_arm = repo.add_package(
                    "t-arm", "1", {"source": "local", "rebuild_on": ["dep-a"]}, pkgver="1.0", arches="aarch64"
                )
                repo.set_pacman({"dep-a": "2-1"})
                repo.set_alarm([("dep-a", "2-1")])
                repo.set_published()
                repo.set_channel("edge", "x86_64", [("t-floor", "2.0-1"), ("t-arm", "1.0-9")])
                repo.set_channel("stable", "x86_64", [("t-floor", "1.0-5")])

                res = repo.run(ci_arches=order)
                self.assertEqual(res.returncode, 1, order)
                self.assertEqual(pkgrel_of(p_diff), "1", order)
                self.assertEqual(pkgrel_of(p_floor), "1", order)
                self.assertEqual(pkgrel_of(p_arm), "2", order)

    def test_carried_trigger_edge_gate_corrupt_db_and_bare_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = FixtureRepo(Path(tmp))
            repo.add_package("t-carried", "1.1", {"source": "local"}, pkgver="0.15.1", arches="aarch64")
            p_linked = repo.add_package(
                "t-linked",
                "3",
                {
                    "source": "local",
                    "rebuild_on": ["t-carried"],
                    "rebuilt_against": {"x86_64": {"t-carried": "0.15.1-1"}, "aarch64": {"t-carried": "0.15.0-2"}},
                },
                arches="x86_64 aarch64",
            )
            bare = repo.pkgbuilds / "dep-bare"
            bare.mkdir()
            (bare / "PKGBUILD").write_text("pkgname=dep-bare\npkgver=9.9\npkgrel=1\narch=(x86_64)\n", encoding="utf-8")
            p_bare = repo.add_package("t-bare", "1", {"source": "local", "rebuild_on": ["dep-bare"]})

            repo.set_pacman({"t-carried": "0.15.1-1", "dep-bare": "2.0-1"})
            repo.set_alarm([("t-carried", "0.15.1-1")])
            repo.set_published()

            # Missing / corrupt edge DB fails the run and leaves carried-dependent untouched
            (repo.stub / "omarchy-edge-aarch64.db.tar.zst").unlink()
            self.assertEqual(repo.run("t-linked", ci_arches="aarch64").returncode, 1)
            (repo.stub / "omarchy-edge-aarch64.db.tar.zst").write_text("not a tar\n", encoding="utf-8")
            self.assertEqual(repo.run("t-linked", ci_arches="aarch64").returncode, 1)
            self.assertEqual(pkgrel_of(p_linked), "3")

            # Older version on edge skips cleanly without bumping
            repo.set_channel("edge", "aarch64", [("t-carried", "0.15.0-2")])
            self.assertEqual(repo.run("t-linked", ci_arches="aarch64").returncode, 0)
            self.assertEqual(pkgrel_of(p_linked), "3")

            # x86-only recipe with `return 1` guard on unsupported arch bumps cleanly under default CI_ARCHES
            p_guard = repo.add_package(
                "t-guard",
                "1",
                {"source": "local", "rebuild_on": ["dep-bare"]},
                arches="x86_64",
                extra_pkgbuild='[[ $CARCH == x86_64 ]] || return 1\n',
            )
            # Matching version on edge bumps cleanly; ci_arches=None exercises unset CI_ARCHES default
            repo.set_channel("edge", "aarch64", [("t-carried", "0.15.1-1.1")])
            res = repo.run(ci_arches=None)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(pkgrel_of(p_linked), "4")
            linked_meta = json.loads((p_linked / ".omarchy/package.json").read_text(encoding="utf-8"))
            self.assertEqual(
                linked_meta["rebuilt_against"],
                {"x86_64": {"t-carried": "0.15.1-1"}, "aarch64": {"t-carried": "0.15.1-1.1"}},
            )
            self.assertEqual(pkgrel_of(p_bare), "2")
            self.assertEqual(pkgrel_of(p_guard), "2")
            # A single-arch x86_64 run on the guarded recipe is a clean no-op
            self.assertEqual(repo.run("t-guard", ci_arches="x86_64").returncode, 0)

    def test_dual_arch_pins_arm_only_and_concurrent_run_serialization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = FixtureRepo(Path(tmp))
            p_dual = repo.add_package(
                "t-dual",
                "1",
                {"source": "local", "rebuild_on": ["dep-a"], "rebuilt_against": {"dep-a": "1.0-1"}},
                arches="x86_64 aarch64",
                extra_pkgbuild="depends_x86_64=('dep-a=1.0')\ndepends_aarch64=('dep-a=1.0')\n",
            )
            p_arm = repo.add_package(
                "t-arm-only",
                "1",
                {"source": "local", "rebuild_on": ["dep-a"]},
                arches="x86_64 aarch64",
                extra_pkgbuild="depends_x86_64=('dep-a=1.0')\ndepends_aarch64=('dep-a=1.0')\n",
            )
            repo.set_pacman({"dep-a": "2.0-1"})
            repo.set_alarm([("dep-a", "3.0-1")])
            repo.set_published()

            # Dual-arch run updates each arch pin to its own repo version
            res = repo.run("t-dual", ci_arches="x86_64 aarch64")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(pkgrel_of(p_dual), "2")
            dual_text = (p_dual / "PKGBUILD").read_text(encoding="utf-8")
            self.assertIn("depends_x86_64=('dep-a=2.0')", dual_text)
            self.assertIn("depends_aarch64=('dep-a=3.0')", dual_text)

            # ARM-only run records only aarch64 and leaves x86_64 pin and record untouched
            repo.set_pacman({})
            res_arm = repo.run("t-arm-only", ci_arches="aarch64")
            self.assertEqual(res_arm.returncode, 0, res_arm.stdout + res_arm.stderr)
            self.assertEqual(pkgrel_of(p_arm), "2")
            arm_meta = json.loads((p_arm / ".omarchy/package.json").read_text(encoding="utf-8"))
            self.assertEqual(arm_meta["rebuilt_against"], {"aarch64": {"dep-a": "3.0-1"}})
            self.assertIn("depends_x86_64=('dep-a=1.0')", (p_arm / "PKGBUILD").read_text(encoding="utf-8"))
            self.assertIn("depends_aarch64=('dep-a=3.0')", (p_arm / "PKGBUILD").read_text(encoding="utf-8"))

            # Concurrent single-arch runs against the same package serialize instead of clobbering each other
            p_race = repo.add_package(
                "t-race",
                "1",
                {"source": "local", "rebuild_on": ["dep-a"], "rebuilt_against": {"x86_64": {"dep-a": "1.0-1"}, "aarch64": {"dep-a": "1.0-1"}}},
                arches="x86_64 aarch64",
                extra_pkgbuild="depends_x86_64=('dep-a=1.0')\ndepends_aarch64=('dep-a=1.0')\n",
            )
            repo.set_pacman({"dep-a": "2.0-1"})
            gate = Path(tmp) / "pacman.entered"
            pacman_stub = repo.stub / "pacman"
            orig_stub = pacman_stub.read_text(encoding="utf-8")
            patched_stub = orig_stub.replace(
                'pkg="$2"\n',
                f'pkg="$2"\ntouch "{gate}"\nsleep 0.35\n',
                1,
            )
            self.assertNotEqual(patched_stub, orig_stub, "pacman stub pattern did not match")
            pacman_stub.write_text(patched_stub, encoding="utf-8")
            base_env = os.environ.copy()
            base_env["PATH"] = f"{repo.stub}:{base_env.get('PATH', '')}"
            base_env["SYNC_REBUILDS_PKGBUILDS_DIR"] = str(repo.pkgbuilds)
            base_env["OMARCHY_PUBLISHED_BASE_URL"] = "http://stub.invalid/published"
            base_env["OMARCHY_ALARM_BASE_URL"] = "http://stub.invalid/alarm"
            env_x86 = {**base_env, "CI_ARCHES": "x86_64"}
            env_arm = {**base_env, "CI_ARCHES": "aarch64"}

            proc_x86 = subprocess.Popen([str(SCRIPT), "t-race"], env=env_x86, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            deadline = time.monotonic() + 5
            while not gate.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(gate.exists(), "x86_64 run never reached pacman stub")
            self.assertIsNone(proc_x86.poll(), "x86_64 run exited before aarch64 overlap began")
            proc_arm = subprocess.Popen([str(SCRIPT), "t-race"], env=env_arm, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            out_x, err_x = proc_x86.communicate(timeout=15)
            out_a, err_a = proc_arm.communicate(timeout=15)
            self.assertEqual(proc_x86.returncode, 0, out_x + err_x)
            self.assertEqual(proc_arm.returncode, 0, out_a + err_a)
            race_text = (p_race / "PKGBUILD").read_text(encoding="utf-8")
            self.assertIn("depends_x86_64=('dep-a=2.0')", race_text)
            self.assertIn("depends_aarch64=('dep-a=3.0')", race_text)
            race_meta = json.loads((p_race / ".omarchy/package.json").read_text(encoding="utf-8"))
            self.assertEqual(race_meta["rebuilt_against"], {"x86_64": {"dep-a": "2.0-1"}, "aarch64": {"dep-a": "3.0-1"}})

    def test_cli_flags_and_unknown_options(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = FixtureRepo(Path(tmp))
            repo.set_published()
            self.assertEqual(repo.run("--bogus").returncode, 1)
            self.assertEqual(repo.run("--self").returncode, 1)
            self.assertEqual(repo.run("does-not-exist").returncode, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
