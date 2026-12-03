package com.ruoyi.hospital.util;

import java.time.Instant;
import java.time.LocalDateTime;
import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;

class PublicBookingNoticeTest
{
    @Test void cutoffUsesElapsedHoursAcrossDaylightSavingChanges()
    {
        LocalDateTime spring = LocalDateTime.parse("2026-03-08T04:30");
        assertEquals(Instant.parse("2026-03-08T06:30:00Z"), PublicBookingNotice.deadline(spring, 2));
        LocalDateTime autumn = LocalDateTime.parse("2026-11-01T02:30");
        assertEquals(Instant.parse("2026-11-01T05:30:00Z"), PublicBookingNotice.deadline(autumn, 2));
        assertFalse(PublicBookingNotice.allowed(LocalDateTime.parse("2026-03-08T02:30"), 2, Instant.EPOCH));
    }

    @Test void noticeIncludesTheExactBoundaryAndZeroNoticeStillRequiresAFutureStart()
    {
        LocalDateTime start = LocalDateTime.parse("2026-12-27T14:00");
        Instant noon = Instant.parse("2026-12-27T17:00:00Z");
        assertTrue(PublicBookingNotice.allowed(start, 2, noon));
        assertFalse(PublicBookingNotice.allowed(start, 2, noon.plusMillis(1)));
        assertTrue(PublicBookingNotice.allowed(start, 0, noon.plusSeconds(7199)));
        assertFalse(PublicBookingNotice.allowed(start, 0, noon.plusSeconds(7200)));
    }
}
