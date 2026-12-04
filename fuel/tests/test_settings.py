import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase


class EnvironmentSettingsTests(TestCase):
    def test_dotenv_supplies_missing_values_and_preserves_shell_values(self):
        settings_file = Path(__file__).resolve().parents[2] / "config" / "settings.py"
        with TemporaryDirectory() as directory:
            project = Path(directory)
            config = project / "config"
            config.mkdir()
            shutil.copyfile(settings_file, config / "settings.py")
            (project / ".env").write_text(
                "GEOAPIFY_API_KEY=test-file-geoapify\n"
                "ORS_API_KEY=test-file-ors\n"
                "DJANGO_DEBUG=0\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import os, runpy\n"
                    "settings = runpy.run_path('config/settings.py')\n"
                    "assert os.environ.get('GEOAPIFY_API_KEY') == 'test-shell-geoapify'\n"
                    "assert os.environ.get('ORS_API_KEY') == 'test-file-ors'\n"
                    "assert settings['DEBUG'] is False\n",
                ],
                cwd=project,
                env={"GEOAPIFY_API_KEY": "test-shell-geoapify"},
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
