package com.ruoyi.hospital.controller;

import java.time.Clock;
import java.time.Instant;
import com.ruoyi.hospital.mapper.TcmClinicSettingMapper;
import com.ruoyi.hospital.util.PublicBookingNotice;
import org.mockito.Mockito;
import org.springframework.test.util.ReflectionTestUtils;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.support.AbstractPlatformTransactionManager;
import org.springframework.transaction.support.DefaultTransactionStatus;

/** Transaction lifecycle for controller tests with in-memory mock services, not rollback proof. */
final class PublicBookingTestTransactions
{
    private PublicBookingTestTransactions() { }

    static void useDefaultNoticeBeforeFixtureDates(TcmPublicBookingController controller)
    {
        ReflectionTestUtils.setField(controller, "clock", Clock.fixed(
                Instant.parse("2026-01-01T15:00:00Z"), PublicBookingNotice.CLINIC_ZONE));
        ReflectionTestUtils.setField(controller, "clinicSettingMapper", Mockito.mock(TcmClinicSettingMapper.class));
    }

    static PlatformTransactionManager withoutResources()
    {
        return new AbstractPlatformTransactionManager() {
            @Override protected Object doGetTransaction() { return new Object(); }
            @Override protected void doBegin(Object transaction, TransactionDefinition definition) { }
            @Override protected void doCommit(DefaultTransactionStatus status) { }
            @Override protected void doRollback(DefaultTransactionStatus status) { }
        };
    }
}
