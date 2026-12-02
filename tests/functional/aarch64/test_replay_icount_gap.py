#!/usr/bin/env python3
#
# Record/replay test for a run without events for more than 2^32
# instructions: the guest counts down a loop of NOPs with no timer and
# no I/O, so the whole loop is one instruction gap in the replay log,
# written as several EVENT_INSTRUCTION records of at most INT32_MAX
# instructions.
#
# With no timer the vCPU runs INT32_MAX instruction slices and holds
# the replay mutex for each, so a host stop only lands between slices.
# A gap that starts at instruction 0 and is ended by a host stop is
# then a whole number of INT32_MAX records. The guest therefore ends
# the first gap itself, about 2^30 instructions into
# the third slice, with a read of the PL031 RTC (an EVENT_CLOCK_HOST),
# so that its last record is a partial one. It then loops over NOPs
# until the host stops it.
#
# SPDX-License-Identifier: GPL-2.0-or-later

import os
import re
import signal
import struct
import subprocess
import sys
import time

from qemu_test import QemuSystemTest


INT32_MAX = (1 << 31) - 1


class ReplayIcountGap(QemuSystemTest):

    # aarch64: x1 = 0x500000, x3 = PL031 base, then 0x500000 iterations
    # of 1022 NOPs, subs and b.ne (1024 instructions each, 5 * 2^30 in
    # all), a read of RTCDR, and an endless loop of 1023 NOPs and a
    # branch. NOP blocks are cheap, so 2^33 instructions take well under
    # a second on an x86 host, but much longer with TCI or a debug build
    NOPS = 1022
    LOOP = (struct.pack('<I', 0xd2a00000 | (0x50 << 5) | 1) +
            struct.pack('<I', 0xd2a00000 | (0x0901 << 5) | 3) +
            struct.pack('<I', 0xd503201f) * NOPS +
            struct.pack('<I', 0xf1000421) +
            struct.pack('<I', 0x54000001 | ((-(NOPS + 1) & 0x7ffff) << 5)) +
            struct.pack('<I', 0xb9400062) +
            struct.pack('<I', 0xd503201f) * (NOPS + 1) +
            struct.pack('<I', 0x14000000 | (-(NOPS + 1) & 0x3ffffff)))

    # Replay stop points around the ends of the first two records, and
    # one past 2^32 (2 * INT32_MAX + 1 is 2^32 - 1)
    BREAKS = [INT32_MAX - 1, INT32_MAX, INT32_MAX + 1,
              2 * INT32_MAX - 1, 2 * INT32_MAX, 2 * INT32_MAX + 1,
              (1 << 32) + 12345]

    # Instructions up to and including the RTC read: two movz, the
    # loop and the ldr
    GAP = (5 << 30) + 3

    # The RTC read comes past the last stop point and within the third
    # slice (5 * 2^30 < 3 * INT32_MAX); the record runs past it
    RECORD_MIN = GAP

    # Seconds for one record or replay segment of up to INT32_MAX
    # instructions; a wait scales with the segments it covers. Keep the
    # totals below the meson timeout of this test (1200 s for both
    # variants)
    SEGMENT_TIMEOUT = 60
    RECORD_TIMEOUT = 5 * SEGMENT_TIMEOUT

    def run_vm(self, mode, rrfile):
        # icount requires TCG to be available
        self.require_accelerator('tcg')
        self.set_machine('virt')
        self.cpu = 'cortex-a57'
        bios = self.scratch_file('loop.bin')
        with open(bios, 'wb') as f:
            f.write(self.LOOP)
        vm = self.get_vm(name=mode)
        vm.add_args('-nodefaults', '-bios', bios,
                    '-icount', 'shift=0,sleep=off,rr=%s,rrfile=%s' %
                    (mode, rrfile))
        if mode == 'replay':
            vm.add_args('-S')
        vm.launch()
        return vm

    def get_icount(self, vm):
        return vm.cmd('query-replay')['icount']

    def segment_timeout(self, instructions):
        return self.SEGMENT_TIMEOUT * max(1, -(-instructions // INT32_MAX))

    def read_events(self, rrfile):
        """Return the events of the log in order as (name, instructions)"""
        dump = self.data_file('..', '..', 'scripts', 'replay-dump.py')
        out = subprocess.run([sys.executable, dump, '-f', rrfile],
                             stdout=subprocess.PIPE, text=True,
                             check=True).stdout
        events = []
        for m in re.finditer(r'^\d+:(\w+)\(\d+\)(?: \+ (\d+) )?', out,
                             re.MULTILINE):
            events.append((m.group(1),
                           int(m.group(2)) if m.group(2) else None))
        return events

    def record(self, rrfile, stop_with_sigterm):
        vm = self.run_vm('record', rrfile)
        start = time.time()
        icount = self.get_icount(vm)
        deadline = start + self.RECORD_TIMEOUT
        while icount < self.RECORD_MIN:
            if time.time() > deadline:
                self.fail('record reached only %d of %d instructions '
                          'in %d s' % (icount, self.RECORD_MIN,
                                       self.RECORD_TIMEOUT))
            time.sleep(0.01)
            icount = self.get_icount(vm)
        # query-replay moves only at the end of a slice, and so does the
        # stop; once the VM is stopped the count is exact and holds
        # through the shutdown: it and replay_finish() call
        # replay_save_instructions() again, but with no instruction run
        # since, so they write no further EVENT_INSTRUCTION
        vm.cmd('stop')
        icount = self.get_icount(vm)
        self.log.info('recorded %d instructions in %.1f s',
                      icount, time.time() - start)
        if stop_with_sigterm:
            os.kill(vm.get_pid(), signal.SIGTERM)
            vm.wait()
        else:
            vm.shutdown()
        self.assertEqual(vm.exitcode(), 0)
        self.assertGreater(os.path.getsize(rrfile), 0)

        events = self.read_events(rrfile)
        self.log.info('events: %s', events)
        records = [n for name, n in events if name == 'EVENT_INSTRUCTION']
        for n in records:
            self.assertTrue(0 < n <= INT32_MAX,
                            'record of %d instructions' % n)
        self.assertEqual(sum(records), icount)

        # The loop is one gap from instruction 0 to the RTC read: an
        # uninterrupted run of records, the first two exactly INT32_MAX,
        # the last a partial one, followed by the clock event; its sum
        # is fixed by the guest program, not by the log
        first = [name for name, _ in events].index('EVENT_INSTRUCTION')
        end = first
        while events[end][0] == 'EVENT_INSTRUCTION':
            end += 1
        gap = [n for _, n in events[first:end]]
        self.log.info('first gap: %s', gap)
        self.assertEqual(events[end][0], 'EVENT_CLOCK_HOST')
        self.assertEqual(gap[:2], [INT32_MAX, INT32_MAX])
        self.assertLess(gap[-1], INT32_MAX)
        self.assertEqual(sum(gap), self.GAP)
        return icount

    def replay(self, rrfile, final):
        vm = self.run_vm('replay', rrfile)
        current = 0
        for icount in self.BREAKS + [final - 1]:
            vm.cmd('replay-break', icount=icount)
            vm.cmd('cont')
            event = vm.events_wait([('STOP', None), ('SHUTDOWN', None)],
                                   timeout=self.segment_timeout(
                                       icount - current))
            self.assertEqual(event['event'], 'STOP',
                             'replay ended before %d' % icount)
            self.assertEqual(self.get_icount(vm), icount)
            current = icount
        # Past the last instruction the log holds the shutdown
        vm.cmd('cont')
        event = vm.events_wait([('STOP', None), ('SHUTDOWN', None)],
                               timeout=self.SEGMENT_TIMEOUT)
        self.assertEqual(event['event'], 'SHUTDOWN',
                         'replay stopped instead of reaching the log end')
        vm.wait()
        self.assertEqual(vm.exitcode(), 0)

    def check(self, name, stop_with_sigterm):
        rrfile = self.scratch_file(name)
        start = time.time()
        final = self.record(rrfile, stop_with_sigterm)
        self.replay(rrfile, final)
        self.log.info('record and replay took %.1f s', time.time() - start)

    def test_quit(self):
        self.check('replay-quit.bin', stop_with_sigterm=False)

    def test_sigterm(self):
        self.check('replay-sigterm.bin', stop_with_sigterm=True)


if __name__ == '__main__':
    QemuSystemTest.main()
