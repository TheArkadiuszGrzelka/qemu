#!/usr/bin/env python3
#
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Record/replay test: migrate a running VM to a file

import struct
import time
from asyncio import TimeoutError as AsyncTimeoutError

from qemu_test import QemuSystemTest


class ReplayMigrate(QemuSystemTest):
    """
    Migrate a running VM to a file while recording and while replaying.
    The migration must complete, the VM must run on after "cont", and
    the replay of the record must run to its end.  A migration that
    pauses before switchover must wait for migrate-continue with the
    monitor still answering; one cancelled there must resume the VM.
    A background snapshot, where the host supports it, must complete
    with the VM running.
    The same without record/replay is the control; there the migration
    file must also load into a new VM.  Record/replay refuses the
    auto-converge and x-colo capabilities.

    The RTC runs on the virtual clock.  The PL031 reads its clock when
    its state is saved; with the default host clock, that read goes into
    the record, and a replay that does not save at the same point waits
    for it forever.
    """

    timeout = 90

    # A QMP command that gets no reply in this time fails the test
    QMP_TIMEOUT = 10.0

    # How long the record of the replay cases runs; the migration in the
    # replay must complete well before the replay reaches the end.
    RECORD_SECONDS = 3.0

    # Loaded as a raw image at 0x40080000; EL1, interrupts masked.  The
    # guest never ends; "quit" ends a run and a record.
    GUEST = (
        0x14000000,     # b     .
    )

    def setUp(self):
        super().setUp()
        self.require_accelerator('tcg')
        self.set_machine('virt')
        self.cpu = 'cortex-a57'
        self.kernel = self.scratch_file('guest.bin')
        with open(self.kernel, 'wb') as f:
            f.write(struct.pack('<%dI' % len(self.GUEST), *self.GUEST))
        self.replay_path = self.scratch_file('replay.bin')
        self.migration_path = self.scratch_file('migration.bin')

    def make_vm(self, name, mode, *args):
        vm = self.get_vm(name=name)
        icount = 'shift=7'
        if mode:
            icount += ',rr=%s,rrfile=%s' % (mode, self.replay_path)
        vm.add_args('-nodefaults', '-net', 'none', '-kernel', self.kernel,
                    '-rtc', 'clock=vm', '-icount', icount, *args)
        vm.launch()
        # pylint: disable=protected-access
        vm._qmp.settimeout(self.QMP_TIMEOUT)
        return vm

    def cmd(self, vm, name, **args):
        try:
            return vm.cmd(name, **args)
        except AsyncTimeoutError:
            self.fail('no reply to %s in %.0f s' % (name, self.QMP_TIMEOUT))

    def quit(self, vm):
        """End @vm, and with it the record if it records"""
        self.cmd(vm, 'quit')
        vm.wait()

    def run_to_end(self, vm):
        """A replay must reach the "quit" that ended the record"""
        vm.event_wait('SHUTDOWN', timeout=30.0)
        vm.wait()

    def wait_migration(self, vm, status='completed'):
        end = time.monotonic() + 30
        while True:
            info = self.cmd(vm, 'query-migrate')
            if info.get('status') not in (None, 'setup', 'active',
                                          'device', 'cancelling'):
                break
            self.assertLess(time.monotonic(), end, 'migration hangs')
            time.sleep(0.05)
        self.assertEqual(info['status'], status, info)

    def migrate(self, vm, how):
        """Migrate the running @vm to a file, then let it run on"""
        if how == 'background':
            ret = vm.qmp('migrate-set-capabilities', capabilities=[
                {'capability': 'background-snapshot', 'state': True}])
            if 'error' in ret:
                self.skipTest(ret['error']['desc'])
            self.assertEqual(self.cmd(vm, 'query-status')['status'],
                             'running')
            self.cmd(vm, 'migrate', uri='file:' + self.migration_path)
            # The VM stops for the device state and runs on
            self.wait_migration(vm)
            vm.event_wait('RESUME', timeout=10.0)
            self.assertEqual(self.cmd(vm, 'query-status')['status'],
                             'running')
            return
        if how:
            self.cmd(vm, 'migrate-set-capabilities', capabilities=[
                {'capability': 'pause-before-switchover', 'state': True}])
        self.assertEqual(self.cmd(vm, 'query-status')['status'], 'running')
        self.cmd(vm, 'migrate', uri='file:' + self.migration_path)
        if how:
            self.wait_migration(vm, 'pre-switchover')
            self.assertEqual(self.cmd(vm, 'query-status')['status'],
                             'finish-migrate')
        if how == 'cancel':
            # The migration thread resumes the VM
            self.cmd(vm, 'migrate_cancel')
            self.wait_migration(vm, 'cancelled')
            vm.event_wait('RESUME', timeout=10.0)
            self.assertEqual(self.cmd(vm, 'query-status')['status'],
                             'running')
            return
        if how:
            self.cmd(vm, 'migrate-continue', state='pre-switchover')
        self.wait_migration(vm)
        vm.event_wait('STOP', timeout=10.0)
        self.assertEqual(self.cmd(vm, 'query-status')['status'],
                         'postmigrate')
        self.cmd(vm, 'cont')
        self.assertEqual(self.cmd(vm, 'query-status')['status'], 'running')

    def check(self, mode, how=None):
        if mode == 'replay':
            vm = self.make_vm('record', 'record')
            time.sleep(self.RECORD_SECONDS)
            self.quit(vm)
        vm = self.make_vm(mode or 'plain', mode)
        self.migrate(vm, how)
        if mode == 'replay':
            self.run_to_end(vm)
        else:
            time.sleep(0.2)
            self.quit(vm)
        if mode:
            # The replay of the record, without the migration, reaches
            # its end too.
            self.run_to_end(self.make_vm('replay-end', 'replay'))
        elif how in (None, 'pause'):
            vm = self.make_vm('incoming', None, '-incoming', 'defer')
            self.cmd(vm, 'migrate-incoming',
                     uri='file:' + self.migration_path)
            self.wait_migration(vm)
            self.cmd(vm, 'cont')
            self.assertEqual(self.cmd(vm, 'query-status')['status'],
                             'running')
            self.quit(vm)

    def test_record(self):
        self.check('record')

    def test_record_pause(self):
        self.check('record', 'pause')

    def test_record_cancel(self):
        self.check('record', 'cancel')

    def test_replay(self):
        self.check('replay')

    def test_replay_pause(self):
        self.check('replay', 'pause')

    def test_replay_cancel(self):
        self.check('replay', 'cancel')

    def test_record_background(self):
        self.check('record', 'background')

    def test_replay_background(self):
        self.check('replay', 'background')

    def test_plain(self):
        self.check(None)

    def test_plain_pause(self):
        self.check(None, 'pause')

    def test_plain_cancel(self):
        self.check(None, 'cancel')

    def test_refused_capabilities(self):
        """
        auto-converge and x-colo run code on the migration thread that
        reads replayed clocks; record/replay refuses them.
        """
        for mode in ('record', 'replay', None):
            vm = self.make_vm(mode or 'plain', mode)
            for cap in ('auto-converge', 'x-colo'):
                caps = [{'capability': cap, 'state': True}]
                if cap == 'x-colo':
                    caps.append({'capability': 'return-path',
                                 'state': True})
                ret = vm.qmp('migrate-set-capabilities', capabilities=caps)
                if mode:
                    self.assertIn('error', ret, (mode, cap))
                    self.assertIn('record/replay', ret['error']['desc'],
                                  (mode, cap))
                elif 'error' in ret:
                    # A build without replication cannot enable x-colo
                    self.assertEqual(cap, 'x-colo', ret)
            if mode != 'replay':
                time.sleep(0.2)
            self.quit(vm)


if __name__ == '__main__':
    QemuSystemTest.main()
