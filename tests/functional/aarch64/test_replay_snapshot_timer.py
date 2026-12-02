#!/usr/bin/env python3
#
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Record/replay test: replay from a snapshot taken at the instruction
# count where a virtual timer is due

import re
import shutil
import struct
import subprocess
import sys
from asyncio import TimeoutError as AsyncTimeoutError

from qemu_test import QemuSystemTest, get_qemu_img


class ReplaySnapshotTimer(QemuSystemTest):
    """
    Record a guest that polls its virtual timer until it fires, take a
    snapshot in the replay at the instruction count of that timer's
    CHECKPOINT_CLOCK_VIRTUAL, where the timer is pending and already
    expired in the saved state, and a control snapshot one instruction
    later.  Replaying from either snapshot, and seeking back onto the
    first one as reverse debugging does, must reach the same guest state
    as the replay from the start.

    The guest keeps a far CNTP timer pending, on QEMU_CLOCK_VIRTUAL as
    well, so that the restored timer list holds a second timer and the
    expired one has to be put back in order ahead of it.
    """

    timeout = 60

    # Loaded as a raw image at 0x40080000; EL1, interrupts masked.
    GUEST = (
        0xd29e8480,     # mov   x0, #62500          1 ms at 62.5 MHz
        0xd51be300,     # msr   cntv_tval_el0, x0
        0xd2800020,     # mov   x0, #1              ENABLE
        0xd51be320,     # msr   cntv_ctl_el0, x0
        0x32007be1,     # mov   w1, #0x7fffffff     about 34 s
        0xd51be201,     # msr   cntp_tval_el0, x1   pending, never due
        0xd51be220,     # msr   cntp_ctl_el0, x0
        0xd2800001,     # mov   x1, #0
        0x91000421,     # 1: add x1, x1, #1         polls until it fires
        0xd53be322,     # mrs   x2, cntv_ctl_el0
        0x3617ffc2,     # tbz   w2, #2, 1b          ISTATUS
        0xd53be043,     # mrs   x3, cntvct_el0      when it was seen
        0xd289c404,     # mov   x4, #20000
        0xf1000484,     # 2: subs x4, x4, #1
        0x54ffffe1,     # b.ne  2b
        0x52800100,     # mov   w0, #0x8
        0x72b08000,     # movk  w0, #0x8400, lsl #16  PSCI SYSTEM_OFF
        0xd4000002,     # hvc   #0
        0x14000000,     # b     .
    )

    SNAPSHOT = 'timer'
    CONTROL = 'control'

    def rr_vm(self, name, rrsnapshot='init', mode='replay', image=None):
        vm = self.get_vm(name=name)
        vm.add_args('-nodefaults', '-net', 'none',
                    '-kernel', self.kernel,
                    '-drive', 'file=%s,if=none,node-name=rr' %
                    (image or self.image),
                    '-icount', 'shift=7,rr=%s,rrfile=%s,rrsnapshot=%s' %
                    (mode, self.replay_path, rrsnapshot))
        if mode == 'replay':
            vm.add_args('-S')
        return vm

    def replay_log(self):
        """Instruction counts of the virtual timer's CHECKPOINT_CLOCK_VIRTUAL
        and of the end of the record"""
        dump = subprocess.check_output(
            [sys.executable, self.build_file('scripts', 'replay-dump.py'),
             '-f', self.replay_path], encoding='utf8')
        icount = 0
        timers = []
        shutdown = False
        for line in dump.splitlines():
            m = re.search(r'EVENT_INSTRUCTION\(0\) \+ \d+ -> (\d+)', line)
            if m:
                icount = int(m.group(1))
            elif 'EVENT_SHUTDOWN' in line:
                shutdown = True
            elif 'EVENT_CP_CLOCK_VIRTUAL(' in line and not shutdown:
                timers.append(icount)
        # The checkpoint is written only when the timer list holds an
        # expired virtual timer (timerlist_run_timers()).  The guest arms
        # CNTV and a CNTP that is never due, so exactly one checkpoint
        # before the shutdown means that at its count N the CNTV timer is
        # pending and expired; a replay stopped at N has not consumed it.
        self.assertEqual(len(timers), 1,
                         'virtual clock checkpoints at %s' % timers)
        self.assertGreater(timers[0], 0)
        return timers[0], icount

    def wait_stop(self, vm, icount, what):
        try:
            vm.event_wait('STOP', timeout=10.0)
        except AsyncTimeoutError:
            self.fail('%s did not reach icount %d' % (what, icount))
        self.assertEqual(vm.cmd('query-replay')['icount'], icount)

    def run_to(self, vm, icount, what):
        vm.cmd('replay-break', icount=icount)
        vm.cmd('cont')
        self.wait_stop(vm, icount, what)

    def state(self, vm):
        return vm.cmd('human-monitor-command',
                      command_line='info registers')

    def save(self, vm, tag):
        vm.cmd('snapshot-save', job_id='save', tag=tag,
               vmstate='rr', devices=['rr'])
        vm.event_wait('JOB_STATUS_CHANGE', timeout=10.0,
                      match={'data': {'id': 'save', 'status': 'concluded'}})
        job = vm.cmd('query-jobs')[0]
        self.assertNotIn('error', job)
        vm.cmd('job-dismiss', id='save')

    def test_snapshot_at_due_timer(self):
        self.require_accelerator('tcg')
        self.set_machine('virt')
        self.cpu = 'cortex-a57'

        self.kernel = self.scratch_file('guest.bin')
        with open(self.kernel, 'wb') as f:
            f.write(struct.pack('<%dI' % len(self.GUEST), *self.GUEST))
        self.image = self.scratch_file('disk.qcow2')
        subprocess.check_call([get_qemu_img(self), 'create', '-q',
                               '-f', 'qcow2', self.image, '1M'])
        self.replay_path = self.scratch_file('replay.bin')

        self.log.info('recording')
        vm = self.rr_vm('record', mode='record')
        vm.launch()
        vm.event_wait('SHUTDOWN', timeout=10.0)
        vm.wait()

        timer, end = self.replay_log()
        last = end - 1
        self.log.info('timer due at icount %d, record ends at %d',
                      timer, end)

        vm = self.rr_vm('save')
        vm.launch()
        self.run_to(vm, timer, 'replay')
        self.save(vm, self.SNAPSHOT)
        self.run_to(vm, timer + 1, 'replay')
        self.save(vm, self.CONTROL)
        vm.shutdown()

        states = {}
        for tag in (self.CONTROL, self.SNAPSHOT):
            vm = self.rr_vm(tag, rrsnapshot=tag)
            vm.launch()
            self.run_to(vm, last, 'replay from snapshot %s' % tag)
            states[tag] = self.state(vm)
            vm.shutdown()

        # Seek back from the end onto the timer snapshot, as reverse
        # debugging does; it must be the nearest one, so drop the control
        # snapshot from a copy of the image.
        seek_image = self.scratch_file('seek.qcow2')
        shutil.copyfile(self.image, seek_image)
        subprocess.check_call([get_qemu_img(self), 'snapshot',
                               '-d', self.CONTROL, seek_image])
        vm = self.rr_vm('reference', image=seek_image)
        vm.launch()
        self.run_to(vm, last, 'replay')
        reference = self.state(vm)
        vm.cmd('replay-seek', icount=last - 1)
        self.wait_stop(vm, last - 1, 'seek onto snapshot %s' % self.SNAPSHOT)
        self.run_to(vm, last, 'replay after the seek')
        states['seek'] = self.state(vm)
        vm.shutdown()

        for name, state in states.items():
            self.assertEqual(state, reference,
                             'guest state after %s differs' % name)


if __name__ == '__main__':
    QemuSystemTest.main()
