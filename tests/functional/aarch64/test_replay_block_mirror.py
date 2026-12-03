#!/usr/bin/env python3
#
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Record/replay test: mirror jobs that drain their node in a coroutine

import struct
import subprocess
import time

from qemu_test import QemuSystemTest, get_qemu_img


class ReplayBlockMirror(QemuSystemTest):
    """
    Run blockdev-mirror and an active block-commit to completion while
    recording and while replaying, with the VM stopped and with it
    running.  Both drain the source node from the job coroutine before
    they complete.  Each job must conclude, and the replay of the record
    must still run to its end, both the one that ran the job and one
    from the init snapshot.  The same without record/replay is the
    control.

    The guest loops forever.  A record runs until the vCPU has passed
    an instruction count and then quits, and a replay stops at that
    count with replay-break before it runs to the end of the log.  A job
    in a running replay must end before the replay reaches that count;
    if it does not, the case records a longer run and tries again.
    """

    timeout = 120

    # Loaded as a raw image at 0x40080000; EL1, interrupts masked
    GUEST = (
        0x14000000,     # b     .
    )

    # Instruction count where a stopped replay runs the job
    BREAK = 1000

    # Instruction count that a record passes and its replay stops at
    END = 1 << 24

    # The same for a job in a running replay, first try; each try more
    # takes four times as many
    END_RUNNING = 1 << 30
    TRIES = 3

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
        self.vms = 0
        self.end = self.END

    def qemu_img(self, *args):
        subprocess.check_call([get_qemu_img(self), *args])

    def make_vm(self, name, mode, stopped):
        self.vms += 1
        vm = self.get_vm(name='%s%d' % (name, self.vms))
        icount = 'shift=7'
        if mode:
            icount += ',rr=%s,rrfile=%s,rrsnapshot=init' % (
                mode, self.replay_path)
        vm.add_args('-nodefaults', '-net', 'none',
                    '-kernel', self.kernel,
                    '-blockdev', 'file,filename=%s,node-name=file'
                    % self.image,
                    '-blockdev', 'qcow2,file=file,node-name=rr',
                    '-device', 'virtio-blk-device,drive=rr',
                    '-icount', icount)
        if stopped:
            vm.add_args('-S')
        vm.launch()
        return vm

    def icount(self, vm):
        return vm.cmd('query-replay')['icount']

    def end_record(self, vm):
        """Let the record pass END instructions, then quit"""
        if vm.cmd('query-status')['status'] != 'running':
            vm.cmd('cont')
        deadline = time.monotonic() + 60
        while self.icount(vm) < self.end:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        vm.shutdown()

    def wait_break(self, vm, icount):
        """Wait until the replay stops at its replay-break at @icount"""
        deadline = time.monotonic() + 60
        while vm.cmd('query-status')['status'] != 'paused':
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.assertEqual(self.icount(vm), icount)

    def end_replay(self, vm):
        """Stop the replay at END, then run it to the end of the log"""
        self.wait_break(vm, self.end)
        vm.cmd('cont')
        vm.event_wait('SHUTDOWN', timeout=60.0)
        vm.wait()

    def node(self, vm, name):
        return [n for n in vm.cmd('query-named-block-nodes')
                if n['node-name'] == name][0]

    def add_image(self, vm, name):
        """Add qcow2 node @name on a new empty image"""
        path = self.scratch_file(name + '.qcow2')
        self.qemu_img('create', '-q', '-f', 'qcow2', path, '1M')
        vm.cmd('blockdev-add', driver='qcow2', node_name=name,
               file={'driver': 'file', 'filename': path})

    def job(self, vm, command, job_id, **args):
        """Run job @command until ready, complete it, check it concluded"""
        vm.cmd(command, job_id=job_id, auto_dismiss=False, **args)
        for status, action in (('ready', 'job-complete'),
                               ('concluded', 'job-dismiss')):
            vm.event_wait('JOB_STATUS_CHANGE', timeout=10.0,
                          match={'data': {'id': job_id,
                                          'status': status}})
            if status == 'concluded':
                job = vm.cmd('query-jobs')[0]
                self.assertNotIn('error', job)
            vm.cmd(action, id=job_id)

    def mirror(self, vm):
        self.add_image(vm, 'target')
        self.job(vm, 'blockdev-mirror', 'mirror', device='rr',
                 target='target', sync='full')
        self.assertEqual(vm.cmd('query-block')[0]['inserted']['node-name'],
                         'target')

    def active_commit(self, vm):
        # blockdev-snapshot makes rr the backing node of top
        self.add_image(vm, 'top')
        vm.cmd('blockdev-snapshot', node='rr', overlay='top')
        self.assertEqual(self.node(vm, 'top')['backing_file_depth'], 1)
        self.job(vm, 'block-commit', 'commit', device='top')
        self.assertEqual(vm.cmd('query-block')[0]['inserted']['node-name'],
                         'rr')

    def replay_running(self, operation):
        """
        Record, then run @operation in the running replay; record a
        longer run if the replay reached its end before the job ended
        """
        self.end = self.END_RUNNING
        for _ in range(self.TRIES):
            self.qemu_img('create', '-q', '-f', 'qcow2', self.image, '1M')
            self.end_record(self.make_vm('record', 'record', False))
            vm = self.make_vm('replay', 'replay', True)
            vm.cmd('replay-break', icount=self.end)
            vm.cmd('cont')
            operation(vm)
            if vm.cmd('query-status')['status'] == 'running':
                return vm
            vm.shutdown()
            self.end *= 4
        self.fail('the replay reached its end before the job ended')

    def check(self, mode, operation, stopped):
        """
        Run @operation in @mode on a stopped or a running VM, then
        check the replay
        """
        self.qemu_img('create', '-q', '-f', 'qcow2', self.image, '1M')
        if mode == 'replay' and not stopped:
            vm = self.replay_running(operation)
        else:
            if mode == 'replay':
                self.end_record(self.make_vm('record', 'record', False))
                vm = self.make_vm('replay', 'replay', True)
                vm.cmd('replay-break', icount=self.BREAK)
                vm.cmd('cont')
                self.wait_break(vm, self.BREAK)
                vm.cmd('replay-break', icount=self.end)
            else:
                vm = self.make_vm(mode or 'plain', mode, stopped)
            operation(vm)
            self.assertEqual(vm.cmd('query-status')['status'],
                             ('paused' if mode == 'replay' else 'prelaunch')
                             if stopped else 'running')

        if mode == 'replay':
            if stopped:
                vm.cmd('cont')
            self.end_replay(vm)
        elif mode == 'record':
            self.end_record(vm)
        else:
            vm.shutdown()

        if mode:
            # The replay from the init snapshot must reach the end of the
            # log too.
            vm = self.make_vm('replay-init', 'replay', True)
            vm.cmd('replay-break', icount=self.end)
            vm.cmd('cont')
            self.end_replay(vm)

    def test_record_mirror(self):
        self.check('record', self.mirror, True)

    def test_record_commit(self):
        self.check('record', self.active_commit, True)

    def test_record_mirror_running(self):
        self.check('record', self.mirror, False)

    def test_record_commit_running(self):
        self.check('record', self.active_commit, False)

    def test_replay_mirror(self):
        self.check('replay', self.mirror, True)

    def test_replay_commit(self):
        self.check('replay', self.active_commit, True)

    def test_replay_mirror_running(self):
        self.check('replay', self.mirror, False)

    def test_replay_commit_running(self):
        self.check('replay', self.active_commit, False)

    def test_plain(self):
        for stopped in (True, False):
            for operation in (self.mirror, self.active_commit):
                self.check(None, operation, stopped)


if __name__ == '__main__':
    QemuSystemTest.main()
