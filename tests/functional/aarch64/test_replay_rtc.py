#!/usr/bin/env python3
#
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Record/replay test: a state save does not change what the guest reads
# from the RTC

import re
import struct
import subprocess
import time
from asyncio import TimeoutError as AsyncTimeoutError

from qemu_test import QemuSystemTest, get_qemu_img


class ReplayRTC(QemuSystemTest):
    """
    The guest reads the PL031 RTC, which runs on the host clock, in a
    loop and keeps the last value, the number of reads, their sum and
    the raw interrupt status in registers.  The record ends with "stop"
    and "quit"; the replay, with -no-shutdown, stops at the same point
    and must hold the same registers.

    A state save in the record (migration, HMP savevm) must leave the
    record replayable without the save.  A save in the replay must not
    take a clock value that belongs to the guest.  A replay from the
    snapshot that rrsnapshot made in the record, and a replay-seek back
    onto it, must reach the same guest state.
    """

    timeout = 90

    QMP_TIMEOUT = 10.0
    RECORD_SECONDS = 2.0
    SAVE_AFTER = 0.7

    # Loaded as a raw image at 0x40080000; EL1, MMU off, interrupts
    # masked.  About 8M instructions between two reads.
    GUEST = (
        0xd2a12025,     # mov   x5, #0x09010000     PL031 on virt
        0xd2800007,     # mov   x7, #0
        0xd2800008,     # mov   x8, #0
        0xb94000a6,     # 1: ldr w6, [x5]           RTCDR
        0x910004e7,     # add   x7, x7, #1          reads
        0x8b060108,     # add   x8, x8, x6          sum of the values
        0xb94014a9,     # ldr   w9, [x5, #0x14]     RTCRIS
        0xd2a00804,     # mov   x4, #0x400000
        0xf1000484,     # 2: subs x4, x4, #1
        0x54ffffe1,     # b.ne  2b
        0x17fffffa,     # b     1b
    )

    def setUp(self):
        super().setUp()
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
        self.migration_path = self.scratch_file('migration.bin')

    def make_vm(self, name, mode, disk=False, rrsnapshot=False, *args):
        vm = self.get_vm(name=name)
        icount = 'shift=7,rr=%s,rrfile=%s' % (mode, self.replay_path)
        if rrsnapshot:
            icount += ',rrsnapshot=init'
        vm.add_args('-nodefaults', '-net', 'none', '-kernel', self.kernel,
                    '-icount', icount, *args)
        if disk or rrsnapshot:
            # For the snapshots.  A migration with a disk aborts in the
            # block layer under record/replay, a separate problem.
            vm.add_args('-drive',
                        'file=%s,if=none,node-name=rr' % self.image)
        if mode == 'replay':
            vm.add_args('-no-shutdown')
        vm.launch()
        # pylint: disable=protected-access
        vm._qmp.settimeout(self.QMP_TIMEOUT)
        return vm

    def cmd(self, vm, name, **args):
        try:
            return vm.cmd(name, **args)
        except AsyncTimeoutError:
            self.fail('no reply to %s in %.0f s' % (name, self.QMP_TIMEOUT))

    def hmp(self, vm, line):
        return self.cmd(vm, 'human-monitor-command', command_line=line)

    def registers(self, vm):
        regs = self.hmp(vm, 'info registers')
        x = {int(n): int(v, 16)
             for n, v in re.findall(r'X(\d\d)=([0-9a-f]{16})', regs)}
        return regs, x

    def wait_stop(self, vm, icount):
        try:
            vm.event_wait('STOP', timeout=30.0)
        except AsyncTimeoutError:
            self.fail('the replay does not reach icount %d' % icount)
        self.assertEqual(self.cmd(vm, 'query-replay')['icount'], icount)

    def run_to(self, vm, icount):
        self.cmd(vm, 'replay-break', icount=icount)
        self.cmd(vm, 'cont')
        self.wait_stop(vm, icount)

    def save(self, vm, how):
        if how == 'migrate':
            self.cmd(vm, 'migrate', uri='file:' + self.migration_path)
            end = time.monotonic() + 30
            while self.cmd(vm, 'query-migrate')['status'] != 'completed':
                self.assertLess(time.monotonic(), end, 'migration hangs')
                time.sleep(0.05)
            vm.event_wait('STOP', timeout=10.0)
            self.cmd(vm, 'cont')
        elif how == 'savevm':
            self.assertEqual(self.hmp(vm, 'savevm mid'), '')

    def record(self, how=None, rrsnapshot=False):
        """Record, with @how saving the state on the way; returns the
        registers at the end and the end of the record"""
        vm = self.make_vm('record', 'record', how == 'savevm', rrsnapshot)
        time.sleep(self.SAVE_AFTER)
        self.save(vm, how)
        time.sleep(self.RECORD_SECONDS - self.SAVE_AFTER)
        self.cmd(vm, 'stop')
        regs, x = self.registers(vm)
        end = self.cmd(vm, 'query-replay')['icount']
        self.cmd(vm, 'quit')
        vm.wait()
        self.assertGreater(x[7], 10, 'the guest read the RTC too seldom')
        self.assertGreater(x[6], 0, 'the RTC reads 0')
        self.log.info('%d RTC reads, record ends at %d', x[7], end)
        return regs, end

    def replay(self, name, regs, how=None, rrsnapshot=False):
        """Replay to the end of the record, with @how saving the state on
        the way; the registers there must be those of the record"""
        vm = self.make_vm(name, 'replay', how == 'savevm', rrsnapshot)
        if how:
            time.sleep(self.SAVE_AFTER / 2)
            self.save(vm, how)
        try:
            vm.event_wait('SHUTDOWN', timeout=30.0)
        except AsyncTimeoutError:
            self.fail('%s stalls at %s' % (name, self.cmd(vm, 'query-replay')))
        self.assertEqual(self.registers(vm)[0], regs,
                         'guest state at the end of %s differs' % name)
        self.cmd(vm, 'quit')
        vm.wait()

    def test_migrate_in_record(self):
        regs, _ = self.record('migrate')
        self.replay('replay', regs)

    def test_migrate_in_replay(self):
        regs, _ = self.record()
        self.replay('replay-migrate', regs, 'migrate')
        self.replay('replay', regs)

    def test_savevm_in_record(self):
        regs, _ = self.record('savevm')
        self.replay('replay', regs)

    def test_savevm_in_replay(self):
        regs, _ = self.record()
        self.replay('replay-savevm', regs, 'savevm')

    def test_rrsnapshot(self):
        regs, end = self.record('savevm', rrsnapshot=True)
        self.replay('replay', regs, rrsnapshot=True)

        # Seek back onto the initial snapshot, as reverse debugging does
        vm = self.make_vm('seek', 'replay', True, True, '-S')
        last = end - 1
        self.run_to(vm, last)
        before = self.registers(vm)[0]
        self.cmd(vm, 'replay-seek', icount=end // 2)
        self.wait_stop(vm, end // 2)
        self.run_to(vm, last)
        self.assertEqual(self.registers(vm)[0], before,
                         'guest state after the seek differs')
        self.cmd(vm, 'quit')
        vm.wait()


if __name__ == '__main__':
    QemuSystemTest.main()
