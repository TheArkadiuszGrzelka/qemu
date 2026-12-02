#!/usr/bin/env python3
#
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Record/replay test: delete internal snapshots while recording or
# replaying

import struct
import subprocess

from qemu_test import QemuSystemTest, get_qemu_img


class ReplaySnapshotDelete(QemuSystemTest):
    """
    Delete internal snapshots with HMP delvm, by overwriting them with
    HMP savevm, with the QMP snapshot-delete job and with
    blockdev-snapshot-delete-internal-sync, while recording and while
    replaying.  Each deletion must succeed and leave the other snapshots
    in place, and the replay of the record must still run to its end,
    both while deleting and from the kept init snapshot.  The same
    without record/replay is the control.
    """

    timeout = 30

    # Loaded as a raw image at 0x40080000; EL1, interrupts masked.
    GUEST = (
        0xd289c404,     # mov   x4, #20000
        0xf1000484,     # 1: subs x4, x4, #1
        0x54ffffe1,     # b.ne  1b
        0x52800100,     # mov   w0, #0x8
        0x72b08000,     # movk  w0, #0x8400, lsl #16  PSCI SYSTEM_OFF
        0xd4000002,     # hvc   #0
        0x14000000,     # b     .
    )

    # Instruction count where the replay stops for the deletions
    BREAK = 1000

    def setUp(self):
        super().setUp()
        self.require_accelerator('tcg')
        self.set_machine('virt')
        self.cpu = 'cortex-a57'
        self.kernel = self.scratch_file('guest.bin')
        with open(self.kernel, 'wb') as f:
            f.write(struct.pack('<%dI' % len(self.GUEST), *self.GUEST))
        self.image = self.scratch_file('disk.qcow2')
        self.replay_path = self.scratch_file('replay.bin')

    def make_vm(self, name, mode, stopped):
        vm = self.get_vm(name=name)
        icount = 'shift=7'
        if mode:
            icount += ',rr=%s,rrfile=%s,rrsnapshot=init' % (
                mode, self.replay_path)
        vm.add_args('-nodefaults', '-net', 'none',
                    '-kernel', self.kernel,
                    '-drive', 'file=%s,if=none,node-name=rr' % self.image,
                    '-icount', icount)
        if stopped:
            vm.add_args('-S')
        vm.launch()
        return vm

    def run_to_end(self, vm):
        vm.cmd('cont')
        vm.event_wait('SHUTDOWN', timeout=10.0)
        vm.wait()

    def hmp(self, vm, command):
        out = vm.cmd('human-monitor-command', command_line=command)
        self.assertNotIn('rror', out, '%s: %s' % (command, out))
        return out

    def snapshots(self, vm):
        out = self.hmp(vm, 'info snapshots')
        return sorted(line.split()[1] for line in out.splitlines()
                      if line[:1].isdigit() or line.startswith('--'))

    def job(self, vm, command, job_id, **args):
        vm.cmd(command, job_id=job_id, **args)
        vm.event_wait('JOB_STATUS_CHANGE', timeout=10.0,
                      match={'data': {'id': job_id,
                                      'status': 'concluded'}})
        job = vm.cmd('query-jobs')[0]
        self.assertNotIn('error', job)
        vm.cmd('job-dismiss', id=job_id)

    def check(self, mode, delete):
        """Run @delete on a stopped VM in @mode, then check the replay"""
        subprocess.check_call([get_qemu_img(self), 'create', '-q',
                               '-f', 'qcow2', self.image, '1M'])
        if mode == 'replay':
            vm = self.make_vm('record', 'record', False)
            vm.event_wait('SHUTDOWN', timeout=10.0)
            vm.wait()
            vm = self.make_vm('replay', 'replay', True)
            vm.cmd('replay-break', icount=self.BREAK)
            vm.cmd('cont')
            vm.event_wait('STOP', timeout=10.0)
            self.assertEqual(vm.cmd('query-replay')['icount'], self.BREAK)
        else:
            vm = self.make_vm(mode or 'plain', mode, True)

        kept = ['init'] if mode else []
        delete(vm)
        self.assertEqual(self.snapshots(vm), sorted(kept + ['s2']))
        self.assertIn(vm.cmd('query-status')['status'],
                      ('prelaunch', 'paused'))
        self.run_to_end(vm)

        if mode:
            # The record, or the replay that deleted the snapshots, ran
            # to its end; the replay from the kept init snapshot must too.
            vm = self.make_vm('replay-init', 'replay', True)
            self.run_to_end(vm)

    def delvm(self, vm):
        self.hmp(vm, 'savevm s1')
        self.hmp(vm, 'savevm s2')
        self.assertIn('s1', self.snapshots(vm))
        self.hmp(vm, 'delvm s1')

    def overwrite(self, vm):
        self.hmp(vm, 'savevm s2')
        self.hmp(vm, 'savevm s2')

    def jobs(self, vm):
        self.job(vm, 'snapshot-save', 'save1', tag='s1', vmstate='rr',
                 devices=['rr'])
        self.job(vm, 'snapshot-save', 'save2', tag='s2', vmstate='rr',
                 devices=['rr'])
        self.job(vm, 'snapshot-delete', 'delete', tag='s1',
                 devices=['rr'])

    def internal_sync(self, vm):
        self.hmp(vm, 'savevm s1')
        self.hmp(vm, 'savevm s2')
        vm.cmd('blockdev-snapshot-delete-internal-sync', device='rr',
               name='s1')

    def all_paths(self, vm):
        for delete in (self.delvm, self.overwrite, self.jobs,
                       self.internal_sync):
            delete(vm)
            self.assertEqual(self.snapshots(vm), ['s2'])
            self.hmp(vm, 'delvm s2')
        self.hmp(vm, 'savevm s2')

    def test_record_delvm(self):
        self.check('record', self.delvm)

    def test_record_overwrite(self):
        self.check('record', self.overwrite)

    def test_record_jobs(self):
        self.check('record', self.jobs)

    def test_record_internal_sync(self):
        self.check('record', self.internal_sync)

    def test_replay_delvm(self):
        self.check('replay', self.delvm)

    def test_replay_overwrite(self):
        self.check('replay', self.overwrite)

    def test_replay_jobs(self):
        self.check('replay', self.jobs)

    def test_replay_internal_sync(self):
        self.check('replay', self.internal_sync)

    def test_plain(self):
        self.check(None, self.all_paths)

if __name__ == '__main__':
    QemuSystemTest.main()
