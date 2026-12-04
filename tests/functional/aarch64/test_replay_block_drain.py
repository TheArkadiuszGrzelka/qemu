#!/usr/bin/env python3
#
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Record/replay test: block graph changes that drain all nodes

import struct
import subprocess

from qemu_test import QemuSystemTest, get_qemu_img


class ReplayBlockDrain(QemuSystemTest):
    """
    Run the block operations that require their node to be drained by
    bdrv_drain_all_begin() while recording and while replaying:
    snapshot deletion (HMP delvm, HMP savevm over an existing name, the
    QMP snapshot-delete job, blockdev-snapshot-delete-internal-sync),
    blockdev-reopen, x-blockdev-set-iothread, blockdev-set-active,
    blockdev-add with a backing node, blockdev-snapshot onto an overlay
    that an earlier blockdev-snapshot added, and the block-stream and
    block-commit jobs.  Each must succeed, and the replay of the record
    must still run to its end, both the one that ran the operation and
    one from the init snapshot.  The same without record/replay is the
    control.

    The test_inflight_* cases run them, savevm and snapshot-save aside,
    which record/replay refuses with a request in flight, in a replay
    that is stopped while a guest read through blkreplay and virtio-blk
    is in flight.  The read must deliver the recorded data at the
    recorded instruction: the console must match the record's.
    """

    timeout = 120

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

    # Instruction count where the replay stops for the operations
    BREAK = 1000

    # Reads sector 0 through the virtio-blk device on the legacy
    # virtio-mmio transport, polls the used ring, prints the sum of the
    # 64-bit words read, the request status and the number of polls in
    # hex on the PL011, then powers off.  Queue at 0x40200000, used ring
    # at +0x1000, request header at +0x2000, data at +0x3000.
    READ_GUEST = (
        0xd2a14014,     # _start: mov x20, #0xa000000
        0xd2800415,     # mov x21, #0x20
        0xb9400a80,     # find: ldr w0, [x20, #0x8]
        0x7100081f,     # cmp w0, #0x2
        0x540000a0,     # b.eq found
        0x91080294,     # add x20, x20, #0x200
        0xf10006b5,     # subs x21, x21, #0x1
        0x54ffff61,     # b.ne find
        0x14000044,     # b off
        0xd2a80416,     # found: mov x22, #0x40200000
        0x52800020,     # mov w0, #0x1
        0xb9007280,     # str w0, [x20, #0x70]
        0x52800060,     # mov w0, #0x3
        0xb9007280,     # str w0, [x20, #0x70]
        0x52820000,     # mov w0, #0x1000
        0xb9002a80,     # str w0, [x20, #0x28]
        0xb900329f,     # str wzr, [x20, #0x30]
        0x52800080,     # mov w0, #0x4
        0xb9003a80,     # str w0, [x20, #0x38]
        0x52820000,     # mov w0, #0x1000
        0xb9003e80,     # str w0, [x20, #0x3c]
        0xd34cfec0,     # lsr x0, x22, #12
        0xb9004280,     # str w0, [x20, #0x40]
        0x528000e0,     # mov w0, #0x7
        0xb9007280,     # str w0, [x20, #0x70]
        0x91400ac1,     # add x1, x22, #0x2, lsl #12
        0x52801fe0,     # mov w0, #0xff
        0x39004020,     # strb w0, [x1, #0x10]
        0xf90002c1,     # str x1, [x22]
        0xd2800200,     # mov x0, #0x10
        0xf2c00020,     # movk x0, #0x1, lsl #32
        0xf2e00020,     # movk x0, #0x1, lsl #48
        0xf90006c0,     # str x0, [x22, #0x8]
        0x91400ec0,     # add x0, x22, #0x3, lsl #12
        0xf9000ac0,     # str x0, [x22, #0x10]
        0xd2804000,     # mov x0, #0x200
        0xf2c00060,     # movk x0, #0x3, lsl #32
        0xf2e00040,     # movk x0, #0x2, lsl #48
        0xf9000ec0,     # str x0, [x22, #0x18]
        0x91004020,     # add x0, x1, #0x10
        0xf90012c0,     # str x0, [x22, #0x20]
        0xd2800020,     # mov x0, #0x1
        0xf2c00040,     # movk x0, #0x2, lsl #32
        0xf90016c0,     # str x0, [x22, #0x28]
        0x52800020,     # mov w0, #0x1
        0x790086c0,     # strh w0, [x22, #0x42]
        0xd5033fbf,     # dmb sy
        0xb900529f,     # str wzr, [x20, #0x50]
        0xd2800017,     # mov x23, #0x0
        0x910006f7,     # poll: add x23, x23, #0x1
        0x796006c0,     # ldrh w0, [x22, #0x1002]
        0x34ffffc0,     # cbz w0, poll
        0x91400ec1,     # add x1, x22, #0x3, lsl #12
        0xd2800018,     # mov x24, #0x0
        0xd2800802,     # mov x2, #0x40
        0xf8408420,     # sum: ldr x0, [x1], #0x8
        0x8b000318,     # add x24, x24, x0
        0xf1000442,     # subs x2, x2, #0x1
        0x54ffffa1,     # b.ne sum
        0x91400ac1,     # add x1, x22, #0x2, lsl #12
        0x39404039,     # ldrb w25, [x1, #0x10]
        0xd2a1201a,     # mov x26, #0x9000000
        0x52806020,     # mov w0, #0x301
        0xb9003340,     # str w0, [x26, #0x30]
        0xaa1803e1,     # mov x1, x24
        0x9400000f,     # bl hex
        0x52800400,     # mov w0, #0x20
        0xb9000340,     # str w0, [x26]
        0xaa1903e1,     # mov x1, x25
        0x9400000b,     # bl hex
        0x52800400,     # mov w0, #0x20
        0xb9000340,     # str w0, [x26]
        0xaa1703e1,     # mov x1, x23
        0x94000007,     # bl hex
        0x52800140,     # mov w0, #0xa
        0xb9000340,     # str w0, [x26]
        0x52800100,     # off: mov w0, #0x8
        0x72b08000,     # movk w0, #0x8400, lsl #16
        0xd4000002,     # hvc #0
        0x14000000,     # b .
        0xd2800782,     # hex: mov x2, #0x3c
        0x9ac22423,     # lsr x3, x1, x2
        0x92400c63,     # and x3, x3, #0xf
        0x9100c064,     # add x4, x3, #0x30
        0x91015c65,     # add x5, x3, #0x57
        0xf100287f,     # cmp x3, #0xa
        0x9a853083,     # csel x3, x4, x5, lo
        0xb9000343,     # str w3, [x26]
        0xf1001042,     # subs x2, x2, #0x4
        0x54ffff0a,     # b.ge 1b
        0xd65f03c0,     # ret
    )

    # The read guest writes QueueNotify with instruction 236, then polls
    # the used ring, 3 instructions per poll.  The replay stops in the
    # first polls, before the read's completion event if the record
    # polled often enough (millions of times here).
    READ_BREAK = 240
    USED_IDX = 0x40201002

    def setUp(self):
        super().setUp()
        self.require_accelerator('tcg')
        self.set_machine('virt')
        self.cpu = 'cortex-a57'
        self.image = self.scratch_file('disk.qcow2')
        self.replay_path = self.scratch_file('replay.bin')
        self.device = False

    def write_guest(self, words):
        self.kernel = self.scratch_file('guest.bin')
        with open(self.kernel, 'wb') as f:
            f.write(struct.pack('<%dI' % len(words), *words))

    def console(self, name):
        return self.scratch_file(name + '.console')

    def make_vm(self, name, mode, stopped):
        vm = self.get_vm(name=name)
        icount = 'shift=7'
        if mode:
            icount += ',rr=%s,rrfile=%s,rrsnapshot=init' % (
                mode, self.replay_path)
        vm.add_args('-nodefaults', '-net', 'none',
                    '-kernel', self.kernel,
                    '-object', 'iothread,id=io0',
                    '-icount', icount)
        if not self.device:
            vm.add_args('-blockdev', 'file,filename=%s,node-name=file'
                        % self.image,
                        '-blockdev', 'qcow2,file=file,node-name=rr')
        else:
            # As in docs/system/replay.rst: blkreplay between the device
            # and a drive, whose node takes the vmstate of the snapshots
            vm.add_args('-drive', 'file=%s,if=none,id=img,node-name=rr,'
                        'file.node-name=file' % self.image,
                        '-drive', 'driver=blkreplay,if=none,image=img,'
                        'id=img-rr,node-name=blkreplay',
                        '-device', 'virtio-blk-device,drive=img-rr,id=vd',
                        '-serial', 'file:%s' % self.console(name))
        if stopped:
            vm.add_args('-S')
        vm.launch()
        return vm

    def run_to_end(self, vm):
        vm.cmd('cont')
        vm.event_wait('SHUTDOWN', timeout=10.0)
        vm.wait()

    def hmp(self, vm, command):
        """Run HMP @command, which prints nothing when it succeeds"""
        out = vm.cmd('human-monitor-command', command_line=command)
        self.assertEqual(out, '', command)

    def node(self, vm, name='rr'):
        return [n for n in vm.cmd('query-named-block-nodes')
                if n['node-name'] == name][0]

    def root(self):
        """The root node of the image, blkreplay's under the device"""
        return 'blkreplay' if self.device else 'rr'

    def snapshots(self, vm):
        return sorted(s['name'] for s in
                      self.node(vm)['image'].get('snapshots', []))

    def overlay(self, vm, name, backing, snapshot=True):
        """
        Add qcow2 node @name over node @backing, with blockdev-snapshot
        if @snapshot, else by naming @backing in blockdev-add
        """
        path = self.scratch_file(name + '.qcow2')
        subprocess.check_call([get_qemu_img(self), 'create', '-q',
                               '-f', 'qcow2', '-F', 'qcow2',
                               '-b', self.image, path])
        vm.cmd('blockdev-add', driver='qcow2', node_name=name,
               backing=None if snapshot else backing,
               file={'driver': 'file', 'filename': path})
        if snapshot:
            vm.cmd('blockdev-snapshot', node=backing, overlay=name)
        self.assertEqual(self.node(vm, name)['backing_file_depth'],
                         self.node(vm, backing)['backing_file_depth'] + 1)

    def job(self, vm, command, job_id, **args):
        if command.startswith('block-'):
            args['auto-dismiss'] = False
        vm.cmd(command, job_id=job_id, **args)
        vm.event_wait('JOB_STATUS_CHANGE', timeout=10.0,
                      match={'data': {'id': job_id,
                                      'status': 'concluded'}})
        job = vm.cmd('query-jobs')[0]
        self.assertNotIn('error', job)
        vm.cmd('job-dismiss', id=job_id)

    def make_image(self):
        subprocess.check_call([get_qemu_img(self), 'create', '-q',
                               '-f', 'qcow2', self.image, '1M'])

    def check(self, mode, operation):
        """Run @operation on a stopped VM in @mode, then check the replay"""
        self.write_guest(self.GUEST)
        self.make_image()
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

        operation(vm)
        self.assertIn(vm.cmd('query-status')['status'],
                      ('prelaunch', 'paused'))
        self.run_to_end(vm)

        if mode:
            # The record, or the replay that ran the operation, reached
            # its end; the replay from the init snapshot must too.
            vm = self.make_vm('replay-init', 'replay', True)
            self.run_to_end(vm)

    def used_idx(self, vm):
        out = vm.cmd('human-monitor-command',
                     command_line='xp /1hx 0x%x' % self.USED_IDX)
        return int(out.split(':')[1], 16)

    def check_inflight(self, operation):
        """
        Record the read guest, stop its replay while the read is in
        flight, run @operation, and check that the replay delivers the
        recorded result, as does a replay from the init snapshot
        """
        self.device = True
        self.write_guest(self.READ_GUEST)
        raw = self.scratch_file('disk.raw')
        words = [0x0101010101010101 * (i + 1) for i in range(64)]
        with open(raw, 'wb') as f:
            f.write(struct.pack('<64Q', *words))
            f.truncate(1 << 20)
        subprocess.check_call([get_qemu_img(self), 'convert', '-q',
                               '-f', 'raw', '-O', 'qcow2', raw, self.image])
        # Record/replay refuses to save a snapshot with a request in
        # flight; the deletions get theirs here.
        for tag in ('s1', 's2'):
            subprocess.check_call([get_qemu_img(self), 'snapshot', '-c',
                                   tag, self.image])

        # The host decides when the read completes in the record; try
        # again if that was too early for the break.
        for _ in range(5):
            vm = self.make_vm('record', 'record', False)
            vm.event_wait('SHUTDOWN', timeout=10.0)
            vm.wait()
            with open(self.console('record')) as f:
                recorded = f.read()
            total, status, polls = (int(x, 16) for x in recorded.split())
            self.assertEqual((total, status), (sum(words) % (1 << 64), 0))
            if polls >= 3:
                break
        self.assertGreaterEqual(polls, 3)

        vm = self.make_vm('replay', 'replay', True)
        vm.cmd('replay-break', icount=self.READ_BREAK)
        vm.cmd('cont')
        vm.event_wait('STOP', timeout=10.0)
        self.assertEqual(vm.cmd('query-replay')['icount'], self.READ_BREAK)
        queue = vm.cmd('x-query-virtio-queue-status',
                       path='/machine/peripheral/vd', queue=0)
        self.assertEqual(queue['inuse'], 1)
        self.assertEqual(self.used_idx(vm), 0)

        operation(vm)
        self.assertEqual(vm.cmd('query-status')['status'], 'paused')
        self.assertEqual(self.used_idx(vm), 0)
        self.run_to_end(vm)
        for name in ('replay', 'replay-init'):
            if name == 'replay-init':
                self.run_to_end(self.make_vm(name, 'replay', True))
            with open(self.console(name)) as f:
                self.assertEqual(f.read(), recorded, name)

    def delete(self, vm, mode):
        """
        Delete snapshot s1 in @mode, keep s2.  Unless check_inflight()
        made them, save both first, with the snapshot-save job in mode
        'jobs'; mode 'overwrite' saves s2 twice instead.
        """
        if mode == 'overwrite':
            self.hmp(vm, 'savevm s2')
            self.hmp(vm, 'savevm s2')
        else:
            if mode == 'jobs' and not self.device:
                for i in (1, 2):
                    self.job(vm, 'snapshot-save', 'save%d' % i,
                             tag='s%d' % i, vmstate='rr', devices=['rr'])
            elif not self.device:
                self.hmp(vm, 'savevm s1')
                self.hmp(vm, 'savevm s2')
            self.assertIn('s1', self.snapshots(vm))
            if mode == 'jobs':
                self.job(vm, 'snapshot-delete', 'delete', tag='s1',
                         devices=['rr'])
            elif mode == 'delvm':
                self.hmp(vm, 'delvm s1')
            else:
                vm.cmd('blockdev-snapshot-delete-internal-sync',
                       device=self.root(), name='s1')
        self.assertNotIn('s1', self.snapshots(vm))
        self.assertIn('s2', self.snapshots(vm))

    def delvm(self, vm):
        self.delete(vm, 'delvm')

    def overwrite(self, vm):
        self.delete(vm, 'overwrite')

    def snapshot_jobs(self, vm):
        self.delete(vm, 'jobs')

    def internal_sync(self, vm):
        self.delete(vm, 'internal_sync')

    def reopen(self, vm):
        # The device writes to the node; it stays read-write.
        for ro in (False,) if self.device else (True, False):
            vm.cmd('blockdev-reopen', options=[{
                'driver': 'qcow2', 'node-name': 'rr', 'file': 'file',
                'read-only': ro}])
            self.assertEqual(self.node(vm)['ro'], ro)

    def set_iothread(self, vm):
        if self.device:
            # The device, without an iothread of its own, keeps its node
            # in the main AioContext.
            res = vm.qmp('x-blockdev-set-iothread', node_name=self.root(),
                         iothread='io0', force=True)
            self.assertEqual(res['error']['desc'], 'Cannot change iothread '
                             'of active block backend')
            return
        for iothread in ('io0', None):
            vm.cmd('x-blockdev-set-iothread', node_name='rr',
                   iothread=iothread, force=True)

    def set_active(self, vm):
        for active in (False, True):
            vm.cmd('blockdev-set-active', node_name=self.root(),
                   active=active)
            self.assertEqual(self.node(vm, self.root())['active'], active)

    def add_backing(self, vm):
        self.overlay(vm, 'top', 'rr', snapshot=False)

    def chain(self, vm, *names):
        """
        Add qcow2 overlays @names, each over the one before, the first
        over node rr.  With a request in flight, blockdev-snapshot would
        wait for it in the drain of its node alone, so the overlays name
        their backing node instead; and blkreplay writes rr, which the
        jobs would have to stop, so the first goes over a node of its own.
        The drains cover all nodes all the same.
        """
        backing = 'rr'
        if self.device:
            backing = 'other'
            path = self.scratch_file('other.qcow2')
            subprocess.check_call([get_qemu_img(self), 'create', '-q',
                                   '-f', 'qcow2', path, '1M'])
            vm.cmd('blockdev-add', driver='qcow2', node_name=backing,
                   file={'driver': 'file', 'filename': path})
        for name in names:
            self.overlay(vm, name, backing, snapshot=not self.device)
            backing = name

    def stream(self, vm):
        self.chain(vm, 'top')
        self.job(vm, 'block-stream', 'stream', device='top')
        self.assertEqual(self.node(vm, 'top')['backing_file_depth'], 0)

    def commit(self, vm):
        self.chain(vm, 'mid', 'top')
        self.job(vm, 'block-commit', 'commit', device='top',
                 top_node='mid')
        self.assertEqual(self.node(vm, 'top')['backing_file_depth'], 1)

    def all_operations(self, vm):
        for operation in (self.delvm, self.overwrite, self.snapshot_jobs,
                          self.internal_sync):
            operation(vm)
            self.hmp(vm, 'delvm s2')
        self.reopen(vm)
        self.set_iothread(vm)
        self.set_active(vm)
        for operation in (self.add_backing, self.stream):
            operation(vm)
            vm.cmd('blockdev-del', node_name='top')
        self.commit(vm)

    def test_record_delvm(self):
        self.check('record', self.delvm)

    def test_record_overwrite(self):
        self.check('record', self.overwrite)

    def test_record_snapshot_jobs(self):
        self.check('record', self.snapshot_jobs)

    def test_record_internal_sync(self):
        self.check('record', self.internal_sync)

    def test_record_reopen(self):
        self.check('record', self.reopen)

    def test_record_set_iothread(self):
        self.check('record', self.set_iothread)

    def test_record_set_active(self):
        self.check('record', self.set_active)

    def test_record_add_backing(self):
        self.check('record', self.add_backing)

    def test_record_stream(self):
        self.check('record', self.stream)

    def test_record_commit(self):
        self.check('record', self.commit)

    def test_replay_delvm(self):
        self.check('replay', self.delvm)

    def test_replay_overwrite(self):
        self.check('replay', self.overwrite)

    def test_replay_snapshot_jobs(self):
        self.check('replay', self.snapshot_jobs)

    def test_replay_internal_sync(self):
        self.check('replay', self.internal_sync)

    def test_replay_reopen(self):
        self.check('replay', self.reopen)

    def test_replay_set_iothread(self):
        self.check('replay', self.set_iothread)

    def test_replay_set_active(self):
        self.check('replay', self.set_active)

    def test_replay_add_backing(self):
        self.check('replay', self.add_backing)

    def test_replay_stream(self):
        self.check('replay', self.stream)

    def test_replay_commit(self):
        self.check('replay', self.commit)

    def test_inflight_delvm(self):
        self.check_inflight(self.delvm)

    def test_inflight_snapshot_jobs(self):
        self.check_inflight(self.snapshot_jobs)

    def test_inflight_internal_sync(self):
        self.check_inflight(self.internal_sync)

    def test_inflight_reopen(self):
        self.check_inflight(self.reopen)

    def test_inflight_set_iothread(self):
        self.check_inflight(self.set_iothread)

    def test_inflight_set_active(self):
        self.check_inflight(self.set_active)

    def test_inflight_add_backing(self):
        self.check_inflight(self.add_backing)

    def test_inflight_stream(self):
        self.check_inflight(self.stream)

    def test_inflight_commit(self):
        self.check_inflight(self.commit)

    def test_plain(self):
        self.check(None, self.all_operations)


if __name__ == '__main__':
    QemuSystemTest.main()
