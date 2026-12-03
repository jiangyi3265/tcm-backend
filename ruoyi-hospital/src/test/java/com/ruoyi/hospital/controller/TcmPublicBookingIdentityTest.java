package com.ruoyi.hospital.controller;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.test.util.ReflectionTestUtils;
import com.alibaba.fastjson2.JSON;
import com.ruoyi.common.exception.ServiceException;
import com.ruoyi.hospital.domain.TcmAppointment;
import com.ruoyi.hospital.domain.TcmPatient;
import com.ruoyi.hospital.mapper.TcmPatientMapper;
import com.ruoyi.hospital.mapper.TcmAppointmentMapper;
import com.ruoyi.hospital.mapper.TcmConsultationMapper;
import com.ruoyi.hospital.service.ITcmPatientFileService;
import com.ruoyi.hospital.service.impl.TcmPatientServiceImpl;
import com.ruoyi.hospital.service.ITcmAppointmentNotificationService;
import com.ruoyi.hospital.service.ITcmAppointmentService;
import com.ruoyi.hospital.service.ITcmPatientService;

/** Exercises the actual public booking endpoint with isolated persisted patient/appointment state. */
class TcmPublicBookingIdentityTest
{
    private final Map<String, TcmPatient> patients = new ConcurrentHashMap<>();
    private final Map<String, TcmAppointment> appointments = new ConcurrentHashMap<>();
    private final ITcmPatientService patientService = mock(ITcmPatientService.class);
    private final ITcmAppointmentService appointmentService = mock(ITcmAppointmentService.class);
    private final ITcmAppointmentNotificationService notifications = mock(ITcmAppointmentNotificationService.class);
    private TcmPublicBookingController controller;
    private final TcmPatientMapper patientMapper = mock(TcmPatientMapper.class);

    @BeforeEach
    void setUp()
    {
        controller = new TcmPublicBookingController();
        PublicBookingTestTransactions.useDefaultNoticeBeforeFixtureDates(controller);
        ReflectionTestUtils.setField(controller, "patientMapper", patientMapper);
        when(patientMapper.selectTcmPatientByIdForUpdate(anyString())).thenAnswer(call -> copy(patients.get(call.getArgument(0))));
        ReflectionTestUtils.setField(controller, "transactionManager", PublicBookingTestTransactions.withoutResources());
        ReflectionTestUtils.setField(controller, "patientService", patientService);
        ReflectionTestUtils.setField(controller, "appointmentService", appointmentService);
        ReflectionTestUtils.setField(controller, "appointmentNotificationService", notifications);
        when(patientService.selectTcmPatientList(any())).thenAnswer(invocation -> {
            List<TcmPatient> result = new ArrayList<>();
            for (TcmPatient patient : patients.values()) result.add(copy(patient));
            return result;
        });
        when(patientService.selectTcmPatientById(anyString())).thenAnswer(invocation -> copy(patients.get(invocation.getArgument(0))));
        when(patientService.insertTcmPatient(any())).thenAnswer(invocation -> {
            TcmPatient patient = invocation.getArgument(0);
            patients.put(patient.getId(), copy(patient));
            return 1;
        });
        when(patientService.updateTcmPatient(any())).thenAnswer(invocation -> {
            TcmPatient patient = invocation.getArgument(0);
            patients.put(patient.getId(), copy(patient));
            return 1;
        });
        when(appointmentService.insertTcmAppointment(any())).thenAnswer(invocation -> {
            TcmAppointment appointment = invocation.getArgument(0);
            appointments.put(appointment.getId(), appointment);
            return 1;
        });
        when(appointmentService.selectTcmAppointmentById(anyString())).thenAnswer(invocation -> appointments.get(invocation.getArgument(0)));
    }

    @Test
    void sharedFamilyEmailAndPhoneKeepSeparateNamesHistoriesAndConsent()
    {
        String alice = book("alice-first", "Alice", "Lee", "family@example.test", "5550100");
        TcmPatient original = patients.get(alice);
        original.setConsentSigned(1);
        original.setConsentToken("alice-only-token");
        original.setPayload("{\"medicalHistory\":\"Alice only\",\"emails\":[\"family@example.test\"]}");
        String bob = book("bob-first", "Bob", "Lee", "family@example.test", "5550100");
        String child = book("child-first", "Charlie", "Lee", "family@example.test", "5550100");
        String aliceAgain = book("alice-repeat", "Alice", "Lee", "family@example.test", "5550100");

        assertNotEquals(alice, bob);
        assertNotEquals(alice, child);
        assertNotEquals(bob, child);
        assertEquals(alice, aliceAgain);
        assertEquals(3, patients.size());
        assertEquals("Alice Lee", patients.get(alice).getName());
        assertEquals("Bob Lee", patients.get(bob).getName());
        assertEquals("Charlie Lee", patients.get(child).getName());
        assertEquals("Alice Lee", JSON.parseObject(appointments.get("alice-first").getPayload()).getString("patientName"));
        assertEquals(1, patients.get(alice).getConsentSigned());
        assertEquals("alice-only-token", patients.get(alice).getConsentToken());
        assertTrue(patients.get(alice).getPayload().contains("Alice only"));
        assertEquals(0, patients.get(bob).getConsentSigned());
        assertFalse(patients.get(bob).getPayload().contains("Alice only"));
        assertEquals(alice, appointments.get("alice-first").getPatientId());
        assertEquals(bob, appointments.get("bob-first").getPatientId());
        verify(notifications).handleAppointmentCreated(appointments.get("bob-first"));
    }

    @Test
    void matchingIgnoresCaseAndRepeatedWhitespaceButKeepsNamePartsDistinct()
    {
        String first = book("first", "Mary Jane", "Lee", "Family@Example.test", "5550100");
        assertEquals(first, book("repeat", " mary\u00a0 jane ", " LEE ", " family@example.test ", "5550101"));
        assertEquals(1, patients.size());
        assertEquals("5550101", patients.get(first).getPhone());
        assertNotEquals(first, book("different", "Mary", "Jane Lee", "family@example.test", "5550101"));
    }

    @Test
    void sharedPhoneAndNameDoNotOverrideDifferentSuppliedEmails()
    {
        String first = book("first", "Alex", "Lee", "one@example.test", "5550100");
        assertNotEquals(first, book("second", "Alex", "Lee", "two@example.test", "5550100"));
        assertEquals("one@example.test", patients.get(first).getEmail());
    }

    @Test
    void missingEmailCannotHijackAnExistingEmailIdentityThroughPhone()
    {
        String first = book("first", "Alex", "Lee", "one@example.test", "5550100");
        assertNotEquals(first, book("second", "Alex", "Lee", null, "5550100"));
    }

    @Test
    void legacyPhoneOnlyBookingsStillReuseTheirOwnRecord()
    {
        String first = book("first", "Alex", "Lee", null, "5550100");
        assertEquals(first, book("second", "Alex", "Lee", null, "5550100"));
        assertEquals(first, book("empty-email", "Alex", "Lee", "", "5550100"));
        assertEquals(first, book("blank-email", "Alex", "Lee", "  ", "5550100"));
        assertNotEquals(first, book("third", "Bob", "Lee", null, "5550100"));
    }

    @Test
    void malformedEmailsAreRejectedBeforeAnyPatientAppointmentOrNotificationAccess()
    {
        String patientId = book("existing", "Alice", "Lee", "alice@example.test", "5550100");
        String originalPatient = JSON.toJSONString(patients.get(patientId));
        String originalAppointment = JSON.toJSONString(appointments.get("existing"));
        clearInvocations(patientService, appointmentService, notifications);

        for (String email : Arrays.asList("not an email", "nobodyexample.test", "a@@example.test",
                "one@example.test,two@example.test", "Alice <alice@example.test>",
                "alice@\nexample.test", "alice\u00a0lee@example.test"))
        {
            ServiceException error = assertThrows(ServiceException.class,
                    () -> book("invalid", "Alice", "Lee", email, "5559999"));
            assertEquals("Enter a valid email address.", error.getMessage());
        }

        verifyNoInteractions(patientService, appointmentService, notifications);
        assertEquals(1, patients.size());
        assertEquals(1, appointments.size());
        assertEquals(originalPatient, JSON.toJSONString(patients.get(patientId)));
        assertEquals(originalAppointment, JSON.toJSONString(appointments.get("existing")));
    }

    @Test
    void plusAddressRemainsAValidBookingContact()
    {
        String patientId = book("plus-email", "Alice", "Lee", "alice+family@example.test", "5550100");

        assertEquals("alice+family@example.test", patients.get(patientId).getEmail());
        assertEquals(patientId, appointments.get("plus-email").getPatientId());
        verify(patientService).savePublicBookingIntakeSummary(eq(patientId), eq("plus-email"), anyMap());
        verify(notifications).handleAppointmentCreated(appointments.get("plus-email"));
    }

    @Test
    void legacyFullNameOnlyImportsMatchBothHistoricalDisplayOrders()
    {
        for (String displayName : Arrays.asList("Lee Alice", "Alice Lee"))
        {
            patients.clear();
            TcmPatient patient = new TcmPatient();
            patient.setId("legacy");
            patient.setName(displayName);
            patient.setEmail("family@example.test");
            patient.setIsActive(1);
            patient.setPractitionerId("doctor-1");
            patients.put(patient.getId(), patient);
            assertEquals("legacy", book(displayName, "Alice", "Lee", "family@example.test", "5550100"));
            assertEquals(1, patients.size());
        }
    }

    @Test
    void returnsToPartialImportWithMatchingFullNameAndVisiblePrimaryEmail()
    {
        String shared = "family@example.test";
        String original = book("initial", "Robin", "Riley", shared, "5550100");
        String relative = book("family", "Avery", "Brown", shared, "5550100");
        TcmPatient imported = patients.get(original);
        imported.setName("Riley Robin");
        imported.setLastName(null);
        imported.setEmail(null);
        imported.setPayload("{\"emails\":[\"Family@Example.test\"]}");
        assertEquals(original, book("repeat", "Robin", "Riley", shared, "+15550100"));
        assertEquals("Robin Riley", patients.get(original).getName());
        assertEquals("Riley", patients.get(original).getLastName());
        assertEquals("Avery Brown", patients.get(relative).getName());
        assertEquals(2, patients.size());

        assertNotEquals(original, book("inverse", "Riley", "Robin", shared, "+15550100"));
    }

    @Test
    void exactFieldsOutrankLegacyDisplayButConflictingOrAmbiguousFieldsDoNotMatch()
    {
        String original = book("initial", "Sasha", "Lee", "family@example.test", "5550100");
        TcmPatient displayOnly = copy(patients.get(original));
        displayOnly.setId("display-only");
        displayOnly.setFirstName(null);
        displayOnly.setLastName(null);
        patients.put(displayOnly.getId(), displayOnly);
        assertEquals(original, book("repeat", "Sasha", "Lee", "family@example.test", "5550100"));
        patients.remove(original);
        displayOnly.setFirstName("Lee");
        assertNotEquals(displayOnly.getId(), book("partial-conflict", "Sasha", "Lee", "family@example.test", "5550100"));
    }

    @Test
    void legacyFullNameOnlyClientRetainsExistingIdentityAndCanonicalSnapshot()
    {
        String id = book("original", "Avery", "Lane", "family@example.test", "5550100");
        assertEquals(id, book("old-client", null, null, "family@example.test", "5550100", "Lane Avery"));
        assertEquals("Avery Lane", patients.get(id).getName());
        assertEquals("Avery Lane", JSON.parseObject(appointments.get("old-client").getPayload()).getString("patientName"));
    }

    @Test
    void reversedNameCanReturnOnlyAfterAnExplicitMergeAndKeepsTheClinicsChosenName()
    {
        String email = "family@example.test";
        String keep = book("first", "Alex", "Lane", email, "5550100");
        String source = book("reverse", "Lane", "Alex", email, "5550100");
        assertNotEquals(keep, source);
        String relative = book("relative", "Sam", "Lane", email, "5550100");
        patients.get(keep).setName("Stale historical name");

        TcmPatientServiceImpl clinic = new TcmPatientServiceImpl();
        ReflectionTestUtils.setField(clinic, "tcmPatientMapper", patientMapper);
        ReflectionTestUtils.setField(clinic, "tcmAppointmentMapper", mock(TcmAppointmentMapper.class));
        ReflectionTestUtils.setField(clinic, "tcmConsultationMapper", mock(TcmConsultationMapper.class));
        ReflectionTestUtils.setField(clinic, "patientFileService", mock(ITcmPatientFileService.class));
        when(patientMapper.updateTcmPatient(any())).thenAnswer(call -> {
            TcmPatient row = call.getArgument(0);
            patients.put(row.getId(), copy(row));
            return 1;
        });
        clinic.mergeTcmPatients(keep, source);
        assertEquals(keep, book("return", "Lane", "Alex", email, "+15550100"));
        assertEquals("Alex", patients.get(keep).getFirstName());
        assertEquals("Lane", patients.get(keep).getLastName());
        assertEquals("Alex Lane", patients.get(keep).getName());
        assertEquals("Alex Lane", JSON.parseObject(appointments.get("return").getPayload()).getString("patientName"));
        assertEquals("Lane", JSON.parseObject(appointments.get("return").getPayload()).getString("firstName"));
        assertEquals("Sam Lane", patients.get(relative).getName());
        assertEquals(3, patients.size());

        // A newly registered person with that precise ordering still wins over the alias.
        TcmPatient exact = copy(patients.get(keep));
        exact.setId("other"); exact.setFirstName("Lane"); exact.setLastName("Alex");
        patients.put(exact.getId(), exact);
        assertEquals("other", book("another", "Lane", "Alex", email, "5550100"));
        patients.remove("other");
        // An incomplete historical namesake and a confirmed alternate order
        // conflict: neither chart is a safe choice for the incoming appointment.
        TcmPatient legacy = copy(patients.get(keep));
        legacy.setId("legacy"); legacy.setFirstName(null); legacy.setLastName(null);
        patients.put(legacy.getId(), legacy);
        String ambiguous = book("ambiguous", "Lane", "Alex", email, "5550100");
        assertNotEquals(keep, ambiguous);
        assertNotEquals(legacy.getId(), ambiguous);
        assertEquals("Alex Lane", patients.get(keep).getName());
        patients.remove(ambiguous);
        patients.remove(legacy.getId());
        // Changing the address invalidates the confirmation, even if names are unchanged.
        patients.get(keep).setEmail("changed@example.test");
        assertNotEquals(keep, book("changed-address", "Lane", "Alex", "changed@example.test", "5550100"));
    }

    @Test
    void splitNameFieldsTakePrecedenceOverAStaleDisplayName()
    {
        String bob = book("first", "Bob", "Lee", "family@example.test", "5550100");
        patients.get(bob).setName("Lee Alice");
        assertNotEquals(bob, book("second", "Alice", "Lee", "family@example.test", "5550100"));
        assertEquals("Bob", patients.get(bob).getFirstName());
    }

    @Test
    void archivedMergedAndInactiveRecordsAreNotResurrected()
    {
        for (String state : Arrays.asList("deleted", "merged", "inactive"))
        {
            patients.clear();
            String previous = book(state, "Alice", "Lee", "family@example.test", "5550100");
            TcmPatient patient = patients.get(previous);
            if (state.equals("deleted")) patient.setDeletedAt("2026-01-01 00:00:00");
            if (state.equals("merged")) patient.setMergedInto("other-record");
            if (state.equals("inactive")) patient.setIsActive(0);
            assertNotEquals(previous, book(state + "-new", "Alice", "Lee", "family@example.test", "5550100"));
        }
    }

    @Test
    void ambiguousHistoricalProfilesAreNotChosenByListOrder()
    {
        String first = book("first", "Alice", "Lee", "family@example.test", "5550100");
        TcmPatient duplicate = copy(patients.get(first));
        duplicate.setId("historical-duplicate");
        duplicate.setPayload("{\"medicalHistory\":\"Separate history\"}");
        patients.put(duplicate.getId(), duplicate);
        String booked = book("new", "Alice", "Lee", "family@example.test", "5550100");
        assertNotEquals(first, booked);
        assertNotEquals(duplicate.getId(), booked);
        assertEquals(3, patients.size());
        assertEquals("{\"medicalHistory\":\"Separate history\"}", patients.get(duplicate.getId()).getPayload());
    }

    @Test
    void simultaneousSameIdentityBookingsCreateOnePatient() throws Exception
    {
        // Delay persistence so an unguarded lookup/insert reliably overlaps.
        doAnswer(invocation -> {
            Thread.sleep(40);
            TcmPatient patient = invocation.getArgument(0);
            patients.put(patient.getId(), copy(patient));
            return 1;
        }).when(patientService).insertTcmPatient(any());
        ExecutorService executor = Executors.newFixedThreadPool(8);
        CountDownLatch start = new CountDownLatch(1);
        List<Future<String>> results = new ArrayList<>();
        try
        {
            for (int i = 0; i < 8; i++)
            {
                final String id = "parallel-" + i;
                results.add(executor.submit(() -> {
                    start.await();
                    return book(id, "Alice", "Lee", "family@example.test", "5550100");
                }));
            }
            start.countDown();
            String patientId = results.get(0).get(5, TimeUnit.SECONDS);
            for (Future<String> result : results) assertEquals(patientId, result.get(5, TimeUnit.SECONDS));
            assertEquals(1, patients.size());
            assertEquals(8, appointments.size());
        }
        finally
        {
            executor.shutdownNow();
        }
    }

    @Test
    void profileRetiredOrIdentityChangedAfterLookupCannotBeReusedOrOverwritten()
    {
        for (String state : List.of("merged", "deleted", "inactive", "name", "email")) {
            patients.clear(); appointments.clear();
            String id = book("initial", "Alice", "Lee", "family@example.test", "5550100");
            doAnswer(call -> {
                TcmPatient current = copy(patients.get(call.getArgument(0)));
                if (state.equals("merged")) current.setMergedInto("other");
                if (state.equals("deleted")) current.setDeletedAt("2026-11-01 09:00:00");
                if (state.equals("inactive")) current.setIsActive(0);
                if (state.equals("name")) current.setFirstName("Beatrice");
                if (state.equals("email")) current.setEmail("other@example.test");
                patients.put(current.getId(), copy(current));
                return current;
            }).when(patientMapper).selectTcmPatientByIdForUpdate(id);
            clearInvocations(patientService, appointmentService, notifications);
            assertThrows(ServiceException.class, () -> book("race", "Alice", "Lee", "family@example.test", "5559999"));
            assertEquals(1, appointments.size());
            assertEquals("5550100", patients.get(id).getPhone());
            verify(patientService, never()).updateTcmPatient(any());
            verify(patientService, never()).insertTcmPatient(any());
            verify(appointmentService, never()).insertTcmAppointment(any());
            verifyNoInteractions(notifications);
        }
    }

    @Test
    void currentSignedProfileSurvivesContactChangeAfterStaleLookup()
    {
        String id = book("initial", "Alice", "Lee", "family@example.test", "5550100");
        TcmPatient stale = copy(patients.get(id));
        patients.get(id).setConsentSigned(1);
        patients.get(id).setPayload("{\"version\":\"signed\"}");
        // Explicit stale ordinary read-view, current locking mapper still reads persisted state.
        doReturn(List.of(stale)).when(patientService).selectTcmPatientList(any());
        assertEquals(id, book("repeat", "Alice", "Lee", "family@example.test", "5559999"));
        assertEquals(1, patients.get(id).getConsentSigned());
        assertTrue(patients.get(id).getPayload().contains("signed"));
        assertEquals("5559999", patients.get(id).getPhone());
    }

    private String book(String id, String first, String last, String email, String phone)
    {
        return book(id, first, last, email, phone, last + " " + first);
    }

    private String book(String id, String first, String last, String email, String phone, String displayName)
    {
        Map<String, Object> body = new LinkedHashMap<>();
        body.put("id", id);
        body.put("firstName", first);
        body.put("lastName", last);
        body.put("patientName", displayName);
        body.put("email", email);
        body.put("phone", phone);
        body.put("practitionerId", "doctor-1");
        body.put("serviceType", "acupuncture");
        body.put("startTime", "2026-11-02 09:00:00");
        body.put("endTime", "2026-11-02 09:30:00");
        return (String) controller.create(body).get("patientId");
    }

    private TcmPatient copy(TcmPatient patient)
    {
        return patient == null ? null : JSON.parseObject(JSON.toJSONString(patient), TcmPatient.class);
    }
}
