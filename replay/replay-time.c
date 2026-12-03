/*
 * replay-time.c
 *
 * Copyright (c) 2010-2015 Institute for System Programming
 *                         of the Russian Academy of Sciences.
 *
 * This work is licensed under the terms of the GNU GPL, version 2 or later.
 * See the COPYING file in the top-level directory.
 *
 */

#include "qemu/osdep.h"
#include "system/replay.h"
#include "replay-internal.h"
#include "qemu/error-report.h"

static __thread unsigned int vmstate_save_depth;

void replay_vmstate_save_begin(void)
{
    vmstate_save_depth++;
}

void replay_vmstate_save_end(void)
{
    assert(vmstate_save_depth);
    vmstate_save_depth--;
}

int64_t replay_save_clock(ReplayClockKind kind, int64_t clock,
                          int64_t raw_icount)
{
    if (vmstate_save_depth) {
        return clock;
    }
    g_assert(replay_file);
    g_assert(replay_mutex_locked());

    /*
     * Due to the caller's locking requirements we get the icount from it
     * instead of using replay_save_instructions().
     */
    replay_advance_current_icount(raw_icount);
    replay_put_event(EVENT_CLOCK + kind);
    replay_put_qword(clock);
    /*
     * A snapshot carries the cached values: a replay that loads it and
     * reads the clock before the log has a new value gets this one.
     */
    qatomic_set(&replay_state.cached_clock[kind], clock);

    return clock;
}

void replay_read_next_clock(ReplayClockKind kind)
{
    unsigned int read_kind = replay_state.data_kind - EVENT_CLOCK;

    assert(read_kind == kind);

    int64_t clock = replay_get_qword();

    replay_check_error();
    replay_finish_event();

    qatomic_set(&replay_state.cached_clock[read_kind], clock);
}

/*! Reads next clock event from the input. */
int64_t replay_read_clock(ReplayClockKind kind, int64_t raw_icount)
{
    if (vmstate_save_depth) {
        /*
         * No replay mutex here: a save in the migration setup phase runs
         * with only the BQL while a vCPU may update the cache.
         */
        return qatomic_read(&replay_state.cached_clock[kind]);
    }
    g_assert(replay_file && replay_mutex_locked());

    replay_advance_current_icount(raw_icount);

    if (replay_next_event_is(EVENT_CLOCK + kind)) {
        replay_read_next_clock(kind);
    }
    return replay_state.cached_clock[kind];
}
