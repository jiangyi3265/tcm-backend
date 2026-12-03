package com.ruoyi.hospital.util;

import java.time.Duration;
import java.time.Instant;
import java.time.LocalDateTime;
import java.time.ZoneId;
import com.ruoyi.hospital.domain.TcmClinicSetting;
import com.ruoyi.hospital.mapper.TcmClinicSettingMapper;

public final class PublicBookingNotice
{
    public static final String KEY = "publicBookingLeadHours";
    public static final int DEFAULT_HOURS = 2;
    public static final int MAX_HOURS = 90 * 24;
    public static final ZoneId CLINIC_ZONE = ZoneId.of("America/Toronto");

    private PublicBookingNotice() {}

    public static int hours(TcmClinicSettingMapper mapper)
    {
        return settingHours(mapper.selectSettingByKey(KEY));
    }

    public static int settingHours(TcmClinicSetting setting)
    {
        if (setting == null || setting.getSettingValue() == null) return DEFAULT_HOURS;
        try
        {
            int hours = Integer.parseInt(setting.getSettingValue().trim());
            return hours >= 0 && hours <= MAX_HOURS ? hours : DEFAULT_HOURS;
        }
        catch (NumberFormatException e)
        {
            return DEFAULT_HOURS;
        }
    }

    public static Instant deadline(LocalDateTime start, int hours)
    {
        return start.atZone(CLINIC_ZONE).toInstant().minus(Duration.ofHours(hours));
    }

    public static boolean allowed(LocalDateTime start, int hours, Instant now)
    {
        if (start == null || CLINIC_ZONE.getRules().getValidOffsets(start).isEmpty()) return false;
        Instant cutoff = deadline(start, hours);
        return hours == 0 ? now.isBefore(cutoff) : !now.isAfter(cutoff);
    }
}
