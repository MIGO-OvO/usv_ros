import os
import shutil
import socket
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from urllib.request import urlopen


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"


class UsvCliScriptTests(unittest.TestCase):
    def _read_script(self, name):
        path = SCRIPTS_DIR / name
        self.assertTrue(path.exists(), f"missing script: {path}")
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("#!/usr/bin/env bash"), f"{name} must use bash shebang")
        self.assertIn("set -euo pipefail", text)
        return text

    def test_web_server_bootstraps_package_root_before_lab_imports(self):
        path = SCRIPTS_DIR / "web_config_server.py"
        text = path.read_text(encoding="utf-8")

        package_root_index = text.index("REPO_ROOT = os.path.dirname(SCRIPT_DIR)")
        lab_import_index = text.index("from scripts.lib.lab_sim.coordinates import")

        self.assertLess(package_root_index, lab_import_index)
        self.assertIn("for _path in (REPO_ROOT, SCRIPT_DIR, MAP_RESOURCES_DIR):", text[:lab_import_index])
        self.assertIn("sys.path.insert(0, _path)", text[:lab_import_index])

    def test_lab_sim_node_bootstraps_package_root_before_lab_imports(self):
        path = SCRIPTS_DIR / "lab_sim_node.py"
        text = path.read_text(encoding="utf-8")

        package_root_index = text.index("REPO_ROOT = os.path.dirname(SCRIPT_DIR)")
        lab_import_index = text.index("from scripts.lib.lab_sim.vessel_model import")

        self.assertLess(package_root_index, lab_import_index)
        self.assertIn("for _path in (REPO_ROOT, SCRIPT_DIR):", text[:lab_import_index])
        self.assertIn("sys.path.insert(0, _path)", text[:lab_import_index])


    def test_cli_and_installer_scripts_exist(self):
        self._read_script("usvctl.sh")
        self._read_script("install_usv_commands.sh")

    def test_installer_links_all_public_commands(self):
        text = self._read_script("install_usv_commands.sh")

        for name in [
            "usvctl",
            "usvon",
            "usvoff",
            "usvrestart",
            "usvstatus",
            "usvhotspot",
            "usvaddr",
            "usvupdate",
            "usvbuild",
            "usvdeploy",
        ]:
            self.assertIn(name, text)

        self.assertIn('TARGET_DIR="${USV_COMMAND_DIR:-$HOME/.local/bin}"', text)
        self.assertIn('ln -s -- "$USVCTL_SCRIPT" "$target"', text)
        self.assertIn("uninstall_commands", text)
        self.assertIn("~/.bashrc", text)

    @unittest.skipUnless(os.name == 'posix' and shutil.which('bash'), 'requires Linux/WSL Bash')
    def test_installer_backs_up_legacy_files_and_broken_symlinks(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            installer = root / 'install_usv_commands.sh'
            installer.write_text((SCRIPTS_DIR / installer.name).read_text(encoding='utf-8'))
            (root / 'usvctl.sh').write_text('#!/usr/bin/env bash\nexit 0\n')
            target = root / 'bin'
            target.mkdir()
            (target / 'usvon').write_text('user command\n')
            (target / 'usvstatus').symlink_to('missing-old-helper')
            env = dict(os.environ, USV_COMMAND_DIR=str(target))
            for _ in range(2):
                result = subprocess.run(['bash', str(installer), 'install'], env=env,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            backups = list(target.glob('.usv-commands-backup.*'))
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / 'usvon').read_text(), 'user command\n')
            self.assertEqual(os.readlink(backups[0] / 'usvstatus'), 'missing-old-helper')
            for name in ('usvon', 'usvstatus', 'usvlogs'):
                self.assertEqual((target / name).resolve(), root / 'usvctl.sh')
            result = subprocess.run(['bash', str(installer), 'uninstall'], env=env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((target / 'usvon').exists())
            self.assertTrue((backups[0] / 'usvon').exists())

    def test_usvctl_dispatches_to_existing_runtime_scripts(self):
        text = self._read_script("usvctl.sh")

        self.assertIn('start_system "$@"', text)
        self.assertIn('"$SCRIPT_DIR/start_usv_all.sh" "$@"', text)
        self.assertIn('"$SCRIPT_DIR/stop_usv_all.sh"', text)
        self.assertIn('"$SCRIPT_DIR/restart_usv_all.sh" "$@"', text)
        self.assertIn('"$SCRIPT_DIR/status_usv_all.sh"', text)

    def test_usvctl_dispatches_hotspot_and_address_helpers(self):
        text = self._read_script("usvctl.sh")

        self.assertIn("hotspot_system()", text)
        self.assertIn("addr_system()", text)
        self.assertIn('sudo -E bash "$SCRIPT_DIR/setup_hotspot.sh" "$@"', text)
        self.assertIn('sudo -E bash "$SCRIPT_DIR/stop_hotspot.sh"', text)
        self.assertIn('"$SCRIPT_DIR/status_usv_all.sh" hotspot', text)
        self.assertIn('"$SCRIPT_DIR/status_usv_all.sh" addr', text)
        self.assertIn("usvhotspot)", text)
        self.assertIn("usvaddr)", text)
        self.assertIn("hotspot|ap)", text)
        self.assertIn("addr|address)", text)

    def test_update_uses_ros_package_git_pull_only(self):
        text = self._read_script("usvctl.sh")

        self.assertIn('git -C "$PKG_DIR" pull --ff-only', text)
        self.assertNotIn('git -C "$WS_DIR" pull', text)

    def test_usvctl_can_restore_runtime_script_permissions(self):
        text = self._read_script("usvctl.sh")

        self.assertIn("ensure_scripts_executable()", text)
        self.assertIn('chmod +x "$SCRIPT_DIR"/*.sh "$SCRIPT_DIR"/*.py "$SCRIPT_DIR"/map_resources/*.sh "$SCRIPT_DIR"/map_resources/*.py', text)

    def test_build_uses_ros_setup_and_catkin_make(self):
        text = self._read_script("usvctl.sh")
        common_env = self._read_script("common_env.sh")

        self.assertIn('ROS_SETUP="/opt/ros/noetic/setup.bash"', common_env)
        self.assertIn('source "$ROS_SETUP"', text)
        self.assertIn('catkin_make "$@"', text)

    @unittest.skipUnless(os.name == 'posix' and shutil.which('bash'), 'requires Linux/WSL Bash')
    def test_router_defaults_to_flight_controller_baud_and_port(self):
        env = dict(os.environ)
        for key in ("FCU_UART_BAUD", "ROUTER_TCP_PORT"):
            env.pop(key, None)
        with tempfile.TemporaryDirectory() as tmp:
            scripts = Path(tmp) / "ws/src/usv_ros/scripts"
            scripts.mkdir(parents=True)
            # Keep host-specific router settings outside the test.
            common = self._read_script("common_env.sh").replace(
                "/etc/default/usv-ros-router", str(Path(tmp) / "router.env"))
            (scripts / "common_env.sh").write_text(common, encoding="utf-8")
            result = subprocess.check_output(
                ["bash", "-c", 'source "$1"; printf "%s %s" "$FCU_UART_BAUD" "$ROUTER_TCP_PORT"',
                 "bash", str(scripts / "common_env.sh")], env=env, text=True)
            self.assertEqual("460800 5760", result)
            (Path(tmp) / "router.env").write_text(
                "FCU_UART_BAUD=230400\nROUTER_TCP_PORT=5761\n", encoding="utf-8")
            result = subprocess.check_output(
                ["bash", "-c", 'source "$1"; printf "%s %s" "$FCU_UART_BAUD" "$ROUTER_TCP_PORT"',
                 "bash", str(scripts / "common_env.sh")], env=env, text=True)
            self.assertEqual("230400 5761", result)

    @unittest.skipUnless(os.name == "posix" and all(shutil.which(cmd) for cmd in
        ("bash", "ss", "curl", "flock")), "requires Linux runtime commands")
    def test_restart_waits_for_its_new_web_listener(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as router, socket.socket() as web:
            root = Path(tmp)
            router.bind(("127.0.0.1", 0))
            web.bind(("127.0.0.1", 0))
            router_port, web_port = router.getsockname()[1], web.getsockname()[1]
            router.close()
            web.close()
            scripts = root / "ws/src/usv_ros/scripts"
            scripts.mkdir(parents=True)
            setup = root / "mock-setup.bash"
            setup.touch()
            for name in ("start_usv_all.sh", "stop_usv_all.sh", "restart_usv_all.sh",
                         "common_env.sh", "mavlink-router-supervisor.sh"):
                script = (SCRIPTS_DIR / name).read_text(encoding="utf-8")
                script = (script.replace("/opt/ros/noetic/setup.bash", str(setup))
                          .replace("$WS_DIR/devel/setup.bash", str(setup))
                          .replace("/etc/default/usv-ros-router", str(root / "router.env")))
                (scripts / name).write_text(script, encoding="utf-8")
            commands = root / "bin"
            commands.mkdir()

            def command(name, source):
                path = commands / name
                path.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(source), encoding="utf-8")
                path.chmod(0o755)
                return path

            command("roscore", "import signal\nsignal.pause()\n")
            command("rostopic", "import os\nfrom pathlib import Path\n"
                    "raise SystemExit(not Path(os.environ['ROSCORE_PID_FILE']).is_file())\n")
            command("rosnode", "import sys\nassert sys.argv[1:] == ['ping', '-c', '1', '/web_config_server']\n")
            command("mavlink-routerd", """
                import http.server, sys
                assert sys.argv[-1] == "/dev/ttyTHS1:460800"
                port = int(sys.argv[sys.argv.index("-t") + 1])
                http.server.HTTPServer(("127.0.0.1", port), http.server.BaseHTTPRequestHandler).serve_forever()
            """)
            web_script = command("web_config_server.py", """
                import http.server, os, sys, time
                class Handler(http.server.BaseHTTPRequestHandler):
                    def do_GET(self):
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(str(os.getpid()).encode())
                time.sleep(1)
                http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
            """)
            command("roslaunch", """
                import os, signal, subprocess, sys
                port = next(arg.split(":=", 1)[1] for arg in sys.argv[1:] if arg.startswith("web_port:="))
                child = subprocess.Popen([sys.executable, os.environ["WEB_SCRIPT"], port], start_new_session=True)
                def stop(signum, frame):
                    child.terminate()
                signal.signal(signal.SIGTERM, stop)
                child.wait()
            """)
            env = dict(os.environ, PATH=f"{commands}:{os.environ['PATH']}", FCU_UART_BAUD="",
                       ROUTER_TCP_PORT=str(router_port), WEB_PORT=str(web_port), USV_BOOT_WAIT_SECONDS="10",
                       ROSCORE_PID_FILE=str(root / "ws/.usv_run/roscore.pid"), WEB_SCRIPT=str(web_script))
            env.pop("USV_RUNTIME_LOCKED", None)
            env.pop("MAVLINK_ROUTERD_BIN", None)

            def lifecycle(name):
                result = subprocess.run(["bash", str(scripts / name)], env=env,
                                        capture_output=True, text=True, timeout=25)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            web_url = f"http://127.0.0.1:{web_port}/api/ui/debug"
            try:
                lifecycle("start_usv_all.sh")
                with urlopen(web_url, timeout=2) as response:
                    pid = response.read()
                for _ in range(2):
                    lifecycle("restart_usv_all.sh")
                    with urlopen(web_url, timeout=2) as response:
                        new_pid = response.read()
                    self.assertNotEqual(pid, new_pid)
                    pid = new_pid
            finally:
                lifecycle("stop_usv_all.sh")
            for port in (router_port, web_port):
                with socket.socket() as probe:
                    self.assertNotEqual(0, probe.connect_ex(("127.0.0.1", port)))

    def test_update_and_build_refuse_running_system(self):
        text = self._read_script("usvctl.sh")

        update_index = text.index("update_system()")
        build_index = text.index("build_system()")
        self.assertIn('require_system_stopped "update"', text[update_index:build_index])
        self.assertIn('require_system_stopped "build"', text[build_index:])
        self.assertIn("use 'usvdeploy'", text)

    def test_deploy_order_is_stop_update_chmod_build_start(self):
        text = self._read_script("usvctl.sh")

        deploy_index = text.index("deploy_system()")
        stop_index = text.index("stop_system", deploy_index)
        update_index = text.index("update_system", deploy_index)
        chmod_index = text.find("ensure_scripts_executable", deploy_index)
        build_index = text.index("build_system", deploy_index)
        start_index = text.index("start_system", deploy_index)

        self.assertNotEqual(chmod_index, -1, "deploy must chmod runtime scripts after update")
        self.assertLess(stop_index, update_index)
        self.assertLess(update_index, chmod_index)
        self.assertLess(chmod_index, build_index)
        self.assertLess(build_index, start_index)

    def test_hotspot_update_scripts_and_gitignore_contracts(self):
        import_sh = self._read_script("import_hotspot_update.sh")
        self.assertIn("--auto-stash", import_sh)
        self.assertIn("-c core.fileMode=false status --porcelain --untracked-files=all", import_sh)
        self.assertIn('git -C "$PKG_DIR" -c core.fileMode=false merge --ff-only "$REMOTE_REF"', import_sh)

        verify_idx = import_sh.index('git -C "$PKG_DIR" bundle verify "$BUNDLE_PATH"')
        stop_idx = import_sh.index('stop_usv_all.sh')
        self.assertLess(verify_idx, stop_idx, "bundle verify must run before stopping running system")

        ps_script = (SCRIPTS_DIR / "push_hotspot_update.ps1").read_text(encoding="utf-8")
        for token in (
            "[switch]$Deploy",
            "[switch]$AllowDirtyLocal",
            "git -C $RepoDir bundle verify",
            "ServerAliveInterval",
            "tmux new-session -d -s usv_deploy",
            "${RAW_BUNDLE:2}",
        ):
            self.assertIn(token, ps_script)
        self.assertNotIn("${RAW_BUNDLE#~/}", ps_script)
        self.assertIn("tail -n +$((printed + 1))", ps_script)
        self.assertNotIn("tmux kill-session -t usv_deploy", ps_script)

        create_bat = (SCRIPTS_DIR / "create_hotspot_update.bat").read_text(encoding="utf-8")
        self.assertIn("push_hotspot_update.ps1", create_bat)
        self.assertIn("--deploy", create_bat)
        self.assertIn("!CUR_ARG:~0,1!", create_bat)
        self.assertNotIn("EnableExtensions EnableDelayedExpansion", create_bat)

        deploy_bat = (SCRIPTS_DIR / "deploy_hotspot_update.bat").read_text(encoding="utf-8")
        self.assertIn("create_hotspot_update.bat", deploy_bat)
        self.assertIn("--deploy", deploy_bat)

        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".usv_updates/", gitignore)

        common_env = self._read_script("common_env.sh")
        bg_idx = common_env.index("start_background_process()")
        self.assertIn("setsid nohup", common_env[bg_idx:])

    @unittest.skipUnless(os.name == "nt" and shutil.which("powershell.exe"), "Windows PowerShell/Batch tests")
    def test_windows_hotspot_deploy_scripts_detached_head_and_arg_safety(self):
        with tempfile.TemporaryDirectory(prefix="usv-win-deploy-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            scripts_dir = repo / "scripts"
            scripts_dir.mkdir(parents=True)
            for name in ("create_hotspot_update.bat", "deploy_hotspot_update.bat", "push_hotspot_update.ps1"):
                (scripts_dir / name).write_text(
                    (SCRIPTS_DIR / name).read_text(encoding="utf-8"),
                    encoding="utf-8",
                )

            env = dict(
                os.environ,
                GIT_AUTHOR_NAME="Test",
                GIT_AUTHOR_EMAIL="test@example.invalid",
                GIT_COMMITTER_NAME="Test",
                GIT_COMMITTER_EMAIL="test@example.invalid",
            )
            subprocess.run(["git", "init", str(repo)], env=env, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            (repo / ".gitignore").write_text(".usv_updates/\n", encoding="utf-8")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], env=env, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            subprocess.run(["git", "-C", str(repo), "checkout", "--detach", "HEAD"], env=env, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

            stub_bin = root / "bin"
            stub_bin.mkdir()
            called_log = root / "called.log"
            (stub_bin / "scp.cmd").write_text(f"@echo off\r\necho scp %*>> \"{called_log}\"\r\nexit /b 0\r\n", encoding="utf-8")
            (stub_bin / "ssh.cmd").write_text(f"@echo off\r\necho ssh %*>> \"{called_log}\"\r\nexit /b 0\r\n", encoding="utf-8")
            env["PATH"] = f"{stub_bin};{env['PATH']}"

            # Detached HEAD must succeed without null-value Trim() error
            res_detached = subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(scripts_dir / "push_hotspot_update.ps1")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(res_detached.returncode, 0, res_detached.stdout)
            self.assertIn("branch=detached", res_detached.stdout)

            # Duplicate --deploy flag via deploy_hotspot_update.bat --deploy must not fail ParameterBindingException
            res_dup = subprocess.run(
                ["cmd.exe", "/c", str(scripts_dir / "deploy_hotspot_update.bat"), "--deploy"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(res_dup.returncode, 0, res_dup.stdout)

            # Exclamation marks in positional args must be preserved (local delayed expansion only)
            res_excl = subprocess.run(
                ["cmd.exe", "/c", str(scripts_dir / "create_hotspot_update.bat"), "jetson@10.42.0.1", "~/dir!1/u.bundle"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertNotEqual(res_excl.returncode, 0, res_excl.stdout)
            self.assertIn("Invalid RemoteBundle: '~/dir!1/u.bundle'", res_excl.stdout)

            # Option injection / unknown flags must be rejected before calling scp/ssh
            before_calls = called_log.read_text(encoding="utf-8") if called_log.exists() else ""
            for cmd in (
                ["cmd.exe", "/c", str(scripts_dir / "create_hotspot_update.bat"), "usv", "--allow-dirty"],
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(scripts_dir / "push_hotspot_update.ps1"), "-Target", "-Fevil.cfg"],
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(scripts_dir / "push_hotspot_update.ps1"), "-RemoteBundle", "--allow-dirty"],
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(scripts_dir / "push_hotspot_update.ps1"), "-NoBuild"],
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(scripts_dir / "push_hotspot_update.ps1"), "-NoAutoStash"],
            ):
                bad = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=20)
                self.assertNotEqual(bad.returncode, 0, f"{cmd} unexpectedly succeeded: {bad.stdout}")
            after_calls = called_log.read_text(encoding="utf-8") if called_log.exists() else ""
            self.assertEqual(before_calls, after_calls)

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash on Linux/WSL")
    def test_remote_deploy_script_liveness_rc_validation_and_health_checks(self):
        ps_text = (SCRIPTS_DIR / "push_hotspot_update.ps1").read_text(encoding="utf-8")
        marker_start = "$RemoteScript = @'\n"
        marker_end = "\n'@\n"
        s_idx = ps_text.index(marker_start) + len(marker_start)
        e_idx = ps_text.index(marker_end, s_idx)
        remote_script = ps_text[s_idx:e_idx]

        with tempfile.TemporaryDirectory(prefix="usv-remote-deploy-") as tmp:
            root = Path(tmp)
            remote_sh = root / "remote_deploy.sh"
            remote_sh.write_text(remote_script, encoding="utf-8")
            syntax = subprocess.run(["bash", "-n", str(remote_sh)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")
            self.assertEqual(syntax.returncode, 0, syntax.stdout)

            ws = root / "ws"
            pkg = ws / "src/usv_ros"
            scripts = pkg / "scripts"
            scripts.mkdir(parents=True)
            bindir = root / "bin"
            bindir.mkdir()

            subprocess.run(["git", "init", str(pkg)], check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            subprocess.run(["git", "-C", str(pkg), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(pkg), "config", "user.email", "t@e.invalid"], check=True)
            (scripts / "import_hotspot_update.sh").write_text("#!/usr/bin/env bash\n# core.fileMode=false --auto-stash\nexit ${MOCK_IMPORT_RC:-0}\n", encoding="utf-8")
            (scripts / "status_usv_all.sh").write_text(
                "#!/usr/bin/env bash\necho 'roscore: RUNNING'\necho 'mavlink_router: RUNNING'\necho 'usv_system: RUNNING'\n"
                "echo 'web_port=listening'\necho \"${MOCK_ROS_NODES:-ros_nodes: ALL_OK (1/1)}\"\n",
                encoding="utf-8",
            )
            (scripts / "import_hotspot_update.sh").chmod(0o755)
            (scripts / "status_usv_all.sh").chmod(0o755)
            subprocess.run(["git", "-C", str(pkg), "add", "."], check=True)
            subprocess.run(["git", "-C", str(pkg), "commit", "-m", "init"], check=True, stdout=subprocess.PIPE)
            head_sha = subprocess.run(["git", "-C", str(pkg), "rev-parse", "HEAD"], check=True, stdout=subprocess.PIPE, encoding="utf-8").stdout.strip()

            base_env = dict(os.environ, HOME=str(root), USV_WS_DIR=str(ws), PATH=f"{bindir}:{os.environ['PATH']}")

            # 1. Existing tmux session must be refused without killing
            tmux_stub = bindir / "tmux"
            tmux_stub.write_text("#!/usr/bin/env bash\nif [[ \"$1\" == \"has-session\" ]]; then exit 0; fi\necho unexpected_tmux_$* >&2\nexit 1\n", encoding="utf-8")
            tmux_stub.chmod(0o755)
            busy_res = subprocess.run(
                ["bash", str(remote_sh), "rel.bundle", "false", "true", head_sha],
                env=base_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=15,
            )
            self.assertNotEqual(busy_res.returncode, 0, busy_res.stdout)
            self.assertIn("another deploy is already running", busy_res.stdout)
            tmux_stub.unlink()

            # 2. Healthy nohup path (no tmux) succeeds with relative bundle under $HOME
            (root / "rel.bundle").write_text("bundle", encoding="utf-8")
            ok_res = subprocess.run(
                ["bash", str(remote_sh), "rel.bundle", "false", "true", head_sha],
                env=base_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=20,
            )
            self.assertEqual(ok_res.returncode, 0, ok_res.stdout)

            # 3. Degraded ros_nodes must fail health check
            deg_env = dict(base_env, MOCK_ROS_NODES="ros_nodes: DEGRADED (running=1 missing=1)")
            deg_res = subprocess.run(
                ["bash", str(remote_sh), "rel.bundle", "false", "true", head_sha],
                env=deg_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=20,
            )
            self.assertNotEqual(deg_res.returncode, 0, deg_res.stdout)
            self.assertIn("runtime health check failed", deg_res.stdout)

            # 4. Non-zero status_usv_all.sh rc or omitted ros_nodes line must fail health check
            (root / "rel.bundle").write_text("bundle", encoding="utf-8")
            bad_rc_env = dict(base_env, MOCK_ROS_NODES="ok_without_ros_nodes_token")
            bad_rc_res = subprocess.run(
                ["bash", str(remote_sh), "rel.bundle", "false", "true", head_sha],
                env=bad_rc_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=20,
            )
            self.assertNotEqual(bad_rc_res.returncode, 0, bad_rc_res.stdout)
            self.assertIn("runtime health check failed", bad_rc_res.stdout)


if __name__ == "__main__":
    unittest.main()
