# weewx-openmeteo installer
# Copyright (C) 2026 Ian Millard
# Distributed under the terms of the GNU General Public License v3 (GPLv3): see LICENSE.
import importlib.util
import os
import sys

import weewx
from weecfg.extension import ExtensionInstaller
from weeutil.weeutil import y_or_n


def loader():
    return OpenMeteoInstaller()


class OpenMeteoInstaller(ExtensionInstaller):
    def __init__(self):
        super().__init__(
            version='1.0.1',
            name='openmeteo',
            description='Add Open-Meteo history and fill gaps: weectl openmeteo',
            author='Ian Millard',
            files=[('bin/user', ['bin/user/openmeteo_history.py'])])

    def configure(self, engine):
        """WeeWX has no way for an extension to add a weectl command, so
        offer to add one. Returns False: weewx.conf is not changed."""
        if int(weewx.__version__.split('.')[0]) < 5:
            sys.exit('This extension needs WeeWX 5.')
        if engine.dry_run:
            return False
        target = os.path.join(engine.root_dict['USER_DIR'], 'openmeteo_history.py')
        spec = importlib.util.spec_from_file_location('openmeteo_history', target)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        direct = '%s %s' % (sys.executable, target)
        noprompt = '-y' in sys.argv or '--yes' in sys.argv
        print("\nTo provide 'weectl openmeteo', a few marked lines have to be added to WeeWX's own file\n"
              "  %s\nWithout them everything still works as\n  %s" % (module.find_weectl(), direct))
        if y_or_n('Add them (y/n)? ', noprompt=noprompt) != 'n':
            try:
                module.set_hook(target)
                print("'weectl openmeteo' is ready. A WeeWX upgrade removes it. To put it back:\n"
                      "  %s hook add" % direct)
            except OSError as e:
                print('It could not be added: %s\nUse the longer command above.' % e)
        print('\n%s\n\nWhen this has finished, restart WeeWX:\n'
              '  sudo systemctl restart weewx\n' % module.CREDIT)
        return False
