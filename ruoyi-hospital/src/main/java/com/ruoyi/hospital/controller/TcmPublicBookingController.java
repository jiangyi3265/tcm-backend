package com.ruoyi.hospital.controller;

import com.ruoyi.hospital.util.BookingNameConfirmation;
import com.ruoyi.hospital.util.PublicBookingNotice;

import java.time.Clock;
import java.time.DayOfWeek;
import java.time.Duration;
import java.time.Instant;
import java.time.LocalDate;
import java.time.LocalDateTime;
import java.time.ZonedDateTime;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeParseException;
import java.time.temporal.TemporalAccessor;
import java.time.temporal.TemporalAdjusters;
import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import com.alibaba.fastjson2.JSON;
import com.alibaba.fastjson2.JSONObject;
import com.ruoyi.common.annotation.Anonymous;
import com.ruoyi.common.core.domain.entity.SysRole;
import com.ruoyi.common.core.domain.entity.SysUser;
import com.ruoyi.common.exception.ServiceException;
import com.ruoyi.hospital.domain.TcmAppointment;
import com.ruoyi.hospital.domain.TcmClinicSetting;
import com.ruoyi.hospital.domain.TcmPatient;
import com.ruoyi.hospital.mapper.TcmPatientMapper;
import com.ruoyi.hospital.domain.TcmRoom;
import com.ruoyi.hospital.domain.TcmServiceType;
import com.ruoyi.hospital.mapper.TcmClinicSettingMapper;
import com.ruoyi.hospital.service.ITcmAppointmentService;
import com.ruoyi.hospital.service.ITcmAppointmentNotificationService;
import com.ruoyi.hospital.service.ITcmPatientService;
import com.ruoyi.hospital.service.ITcmRoomService;
import com.ruoyi.hospital.service.ITcmServiceTypeService;
import com.ruoyi.hospital.util.EmailAddressValidator;
import com.ruoyi.hospital.utils.PayloadUtils;
import com.ruoyi.system.mapper.SysUserMapper;

@Anonymous
@RestController
@RequestMapping("/api/public-booking")
public class TcmPublicBookingController
{
    private Clock clock = Clock.system(PublicBookingNotice.CLINIC_ZONE);
    private static final DateTimeFormatter MYSQL_DATETIME = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss");
    private static final DateTimeFormatter TIME_LABEL = DateTimeFormatter.ofPattern("HH:mm");
    private static final int DEFAULT_PUBLIC_ADVANCE_DAYS = 15;
    private static final int DEFAULT_PUBLIC_DRIP_WINDOW_DAYS = 7;
    private static final int DEFAULT_PUBLIC_DRIP_MINUTES = 60;
    private static final int MIN_RELEASE_MINUTES = 10;

    @Autowired
    private PlatformTransactionManager transactionManager;

    @Autowired
    private ITcmAppointmentService appointmentService;

    @Autowired
    private ITcmPatientService patientService;

    @Autowired
    private TcmPatientMapper patientMapper;

    @Autowired
    private ITcmRoomService roomService;

    @Autowired
    private ITcmServiceTypeService serviceTypeService;

    @Autowired
    private SysUserMapper userMapper;

    @Autowired
    private TcmClinicSettingMapper clinicSettingMapper;

    @Autowired
    private ITcmAppointmentNotificationService appointmentNotificationService;

    @GetMapping("/options")
    public Map<String, Object> options()
    {
        PublicBookingSettings settings = loadPublicBookingSettings();
        LocalDate today = LocalDate.now(clock);
        LocalDate publicWindowEnd = today.plusDays(settings.advanceDays - 1L);
        Map<String, Object> result = new LinkedHashMap<>();
        List<Map<String, Object>> services = new ArrayList<>();
        for (TcmServiceType serviceType : serviceTypeService.selectAll())
        {
            if (serviceType.getPublicVisible() != null && serviceType.getPublicVisible() == 0)
            {
                continue;
            }
            services.add(PayloadUtils.flattenServiceType(serviceType));
        }
        result.put("serviceTypes", services);
        result.put("rooms", buildRooms());
        result.put("practitioners", buildPractitioners());
        result.put("publicWindowStart", today.toString());
        result.put("publicWindowEnd", publicWindowEnd.toString());
        result.put("publicBooking", flattenPublicBookingSettings(settings));
        return result;
    }

    @GetMapping("/availability")
    public Map<String, Object> availability(
            @RequestParam String date,
            @RequestParam String serviceType,
            @RequestParam(required = false) String practitionerId,
            @RequestParam(required = false) String roomId)
    {
        Map<String, Object> schedule = buildPublicSchedule(date, date, serviceType, practitionerId, roomId);
        List<Map<String, Object>> days = toMapList(schedule.get("days"));
        Map<String, Object> matchedDay = null;
        for (Map<String, Object> day : days)
        {
            if (date.equals(trim(day.get("date"))))
            {
                matchedDay = day;
                break;
            }
        }

        Map<String, Object> result = new LinkedHashMap<>();
        result.put("date", date);
        result.put("serviceType", serviceType);
        result.put("slotStepMinutes", schedule.get("slotStepMinutes"));
        result.put("duration", schedule.get("duration"));
        result.put("practitionerBusyMinutes", schedule.get("practitionerBusyMinutes"));
        result.put("publicWindowStart", schedule.get("publicWindowStart"));
        result.put("publicWindowEnd", schedule.get("publicWindowEnd"));
        result.put("serverTimeMs", schedule.get("serverTimeMs"));
        result.put("publicBooking", schedule.get("publicBooking"));
        result.put("slots", matchedDay != null ? toMapList(matchedDay.get("slots")) : new ArrayList<>());
        return result;
    }

    @GetMapping("/schedule")
    public Map<String, Object> schedule(
            @RequestParam(required = false) String date,
            @RequestParam(required = false) String weekStart,
            @RequestParam String serviceType,
            @RequestParam(required = false) String practitionerId,
            @RequestParam(required = false) String roomId)
    {
        return buildPublicSchedule(date, weekStart, serviceType, practitionerId, roomId);
    }

    @PostMapping("")
    public Map<String, Object> create(@RequestBody Map<String, Object> body)
    {
        body.put("bookingSource", "public");
        String firstName = trim(body.get("firstName"));
        String lastName = trim(body.get("lastName"));
        String patientName = resolvePatientName(firstName, lastName, trim(body.get("patientName")));
        String phone = trim(body.get("phone"));
        String email = trim(body.get("email"));
        if (hasText(email) && !EmailAddressValidator.isValid(email))
        {
            throw new ServiceException("Enter a valid email address.");
        }
        Map<String, Object> intakeSummary = normalizePublicBookingIntake(body);

        // Share the internal controller's singleton monitor through commit, including identity lookup.
        // This is an application-instance lock, not a cross-server booking guarantee.
        synchronized (appointmentService)
        {
            return new TransactionTemplate(transactionManager).execute(status ->
                    createBooking(body, patientName, firstName, lastName, phone, email, intakeSummary));
        }
    }

    private Map<String, Object> createBooking(Map<String, Object> body, String patientName, String firstName,
            String lastName, String phone, String email, Map<String, Object> intakeSummary)
    {
        LocalDateTime start = parseBookingTime(trim(body.get("startTime")));
        if (start == null) throw new ServiceException("Enter a valid appointment start time.");
        int leadHours = PublicBookingNotice.hours(clinicSettingMapper);
        requireBookingNotice(start, leadHours);
        body.put("startTime", formatDateTime(start));
        if (body.get("endTime") != null)
        {
            LocalDateTime end = parseBookingTime(trim(body.get("endTime")));
            if (end == null) throw new ServiceException("Enter a valid appointment end time.");
            body.put("endTime", formatDateTime(end));
        }
        TcmPatient patient = findOrCreatePatient(patientName, firstName, lastName, phone, email);
        body.put("patientName", patient.getName());
        TcmAppointment appointment = PayloadUtils.toAppointment(body);
        appointment.setPatientId(patient.getId());
        appointment.setStatus("booked");
        appointmentService.insertTcmAppointment(appointment);

        TcmAppointment created = appointmentService.selectTcmAppointmentById(appointment.getId());
        if (patient.getPractitionerId() == null || patient.getPractitionerId().trim().isEmpty())
        {
            patient.setPractitionerId(created.getPractitionerId());
            patientService.updateTcmPatient(patient);
        }
        patientService.savePublicBookingIntakeSummary(patient.getId(), created.getId(), intakeSummary);
        // A lock wait during the write can take a previously available start past its deadline.
        requireBookingNotice(start, leadHours);
        appointmentNotificationService.handleAppointmentCreated(created);

        Map<String, Object> result = new LinkedHashMap<>();
        result.put("appointment", PayloadUtils.flatten(created));
        result.put("patientId", patient.getId());
        return result;
    }

    private void requireBookingNotice(LocalDateTime start, int leadHours)
    {
        if (!PublicBookingNotice.allowed(start, leadHours, clock.instant()))
        {
            throw new ServiceException(leadHours == 0 ? "Select a future appointment time."
                    : "Please book at least " + leadHours + (leadHours == 1 ? " hour" : " hours") + " in advance.");
        }
    }

    @GetMapping("/manage/{token}")
    public Map<String, Object> manageInfo(@org.springframework.web.bind.annotation.PathVariable String token)
    {
        return appointmentNotificationService.getManageInfo(token);
    }

    @PostMapping("/manage/{token}/cancel")
    public Map<String, Object> cancel(
            @org.springframework.web.bind.annotation.PathVariable String token,
            @RequestBody(required = false) Map<String, Object> body)
    {
        String source = body != null && body.get("source") != null
                ? String.valueOf(body.get("source")).trim()
                : "patient_public";
        TcmAppointment appointment = appointmentNotificationService.cancelByManageToken(token, source);
        Map<String, Object> result = new LinkedHashMap<>();
        result.put("ok", true);
        result.put("appointment", PayloadUtils.flatten(appointment));
        return result;
    }

    private Map<String, Object> buildPublicSchedule(
            String date,
            String weekStart,
            String serviceType,
            String practitionerId,
            String roomId)
    {
        String anchor = resolveScheduleAnchor(date, weekStart);
        LocalDate anchorDate = parseDate(anchor);
        if (anchorDate == null)
        {
            throw new ServiceException("invalid date");
        }

        PublicBookingSettings settings = loadPublicBookingSettings();
        Instant now = clock.instant();
        LocalDate today = LocalDate.ofInstant(now, PublicBookingNotice.CLINIC_ZONE);
        LocalDate publicWindowEnd = today.plusDays(settings.advanceDays - 1L);
        LocalDate normalizedWeekStart = anchorDate.with(TemporalAdjusters.previousOrSame(DayOfWeek.MONDAY));
        List<Map<String, Object>> practitioners = filterPractitionersForService(buildPractitioners(), serviceType);

        Map<String, Object> result = new LinkedHashMap<>();
        result.put("date", anchorDate.toString());
        result.put("weekStart", normalizedWeekStart.toString());
        result.put("weekEnd", normalizedWeekStart.plusDays(6).toString());
        result.put("serviceType", serviceType);
        result.put("roomId", roomId);
        result.put("publicWindowStart", today.toString());
        result.put("publicWindowEnd", publicWindowEnd.toString());
        result.put("publicBooking", flattenPublicBookingSettings(settings));
        result.put("serverTimeMs", now.toEpochMilli());

        if (practitionerId != null && !practitionerId.trim().isEmpty())
        {
            requirePractitioner(practitioners, practitionerId);
            boolean practitionerDripEnabled = resolvePractitionerDripEnabled(practitioners, practitionerId);
            Map<String, Object> rawSchedule = appointmentService.getWeeklySchedule(anchor, serviceType, practitionerId, roomId);
            int slotStepMinutes = parsePositiveInt(rawSchedule.get("slotStepMinutes"), MIN_RELEASE_MINUTES);
            result.put("practitionerId", practitionerId);
            result.put("duration", rawSchedule.get("duration"));
            result.put("practitionerBusyMinutes", rawSchedule.get("practitionerBusyMinutes"));
            result.put("slotMinutes", rawSchedule.get("slotMinutes"));
            result.put("slotStepMinutes", slotStepMinutes);
            result.put("days", buildPublicPractitionerDays(
                    toMapList(rawSchedule.get("days")),
                    normalizedWeekStart,
                    settings,
                    now,
                    publicWindowEnd,
                    practitionerId,
                    slotStepMinutes,
                    practitionerDripEnabled));
            return result;
        }

        result.put("practitionerId", null);
        result.put("slotMinutes", null);
        result.put("duration", null);
        result.put("practitionerBusyMinutes", null);
        Map<LocalDate, Map<String, Object>> weekDays = initPublicWeek(normalizedWeekStart);
        // 聚合视图("所有医师")：逐位医师按各自的 overlap 步进单独生成并做滴灌释放，
        // 再合并到同一周。避免所有医师共用一个 min(overlap) 全局步进，导致
        // 例如 Yuanyuan(overlap1=30) 被错误地按 20min 步进生成时段。
        int aggregatedStep = MIN_RELEASE_MINUTES;
        boolean metadataResolved = false;
        for (Map<String, Object> practitioner : practitioners)
        {
            String currentPractitionerId = trim(practitioner.get("id"));
            if (currentPractitionerId == null || currentPractitionerId.isEmpty())
            {
                continue;
            }

            Map<String, Object> practitionerSchedule;
            try
            {
                practitionerSchedule = appointmentService.getWeeklySchedule(
                        anchor, serviceType, currentPractitionerId, roomId);
            }
            catch (ServiceException ignored)
            {
                // 个别医师不支持该服务等异常时跳过，不影响其他医师的时段聚合
                continue;
            }

            int practitionerStep = parsePositiveInt(
                    practitionerSchedule.get("slotStepMinutes"), MIN_RELEASE_MINUTES);
            if (!metadataResolved)
            {
                result.put("slotMinutes", practitionerSchedule.get("slotMinutes"));
                result.put("duration", practitionerSchedule.get("duration"));
                result.put("practitionerBusyMinutes", practitionerSchedule.get("practitionerBusyMinutes"));
                aggregatedStep = practitionerStep;
                metadataResolved = true;
            }
            else
            {
                aggregatedStep = Math.min(aggregatedStep, practitionerStep);
            }

            List<Map<String, Object>> practitionerDays = buildPublicPractitionerDays(
                    toMapList(practitionerSchedule.get("days")),
                    normalizedWeekStart,
                    settings,
                    now,
                    publicWindowEnd,
                    currentPractitionerId,
                    practitionerStep,
                    Boolean.TRUE.equals(practitioner.get("dripEnabled")));
            mergePractitionerWeek(weekDays, practitionerDays);
        }

        result.put("slotStepMinutes", aggregatedStep);
        result.put("days", finalizeMergedWeek(weekDays));
        return result;
    }

    private List<Map<String, Object>> buildPublicPractitionerDays(
            List<Map<String, Object>> rawDays,
            LocalDate normalizedWeekStart,
            PublicBookingSettings settings,
            Instant now,
            LocalDate publicWindowEnd,
            String practitionerId,
            int slotStepMinutes,
            boolean dripEnabled)
    {
        LocalDate today = LocalDate.ofInstant(now, PublicBookingNotice.CLINIC_ZONE);
        Map<LocalDate, Map<String, Object>> weekDays = initPublicWeek(normalizedWeekStart);
        for (Map<String, Object> rawDay : rawDays)
        {
            LocalDate day = parseDate(trim(rawDay.get("date")));
            if (day == null)
            {
                continue;
            }
            Map<String, Object> dayResult = weekDays.get(day);
            if (dayResult == null)
            {
                continue;
            }
            List<SlotInfo> slotInfos = toSlotInfos(rawDay.get("slots"));
            List<Map<String, Object>> releasedSlots = buildPublicReleasedSlots(
                    slotInfos,
                    rawDay,
                    settings,
                    now,
                    today,
                    publicWindowEnd,
                    day,
                    practitionerId,
                    slotStepMinutes,
                    dripEnabled);
            dayResult.put("slots", releasedSlots);
            dayResult.put("availableCount", releasedSlots.size());
            dayResult.put("releaseMode", dripEnabled && shouldApplyDrip(day, settings, today) ? "drip" : "full");
        }
        return finalizeMergedWeek(weekDays);
    }

    private List<Map<String, Object>> buildPublicReleasedSlots(
            List<SlotInfo> slotInfos,
            Map<String, Object> rawDay,
            PublicBookingSettings settings,
            Instant now,
            LocalDate today,
            LocalDate publicWindowEnd,
            LocalDate day,
            String practitionerId,
            int slotStepMinutes,
            boolean dripEnabled)
    {
        List<Map<String, Object>> releasedSlots = new ArrayList<>();
        if (day == null || day.isBefore(today) || day.isAfter(publicWindowEnd))
        {
            return releasedSlots;
        }

        boolean applyDrip = dripEnabled && shouldApplyDrip(day, settings, today);
        int resolvedStep = Math.max(MIN_RELEASE_MINUTES, slotStepMinutes);
        List<SlotInfo> available = new ArrayList<>();
        for (SlotInfo slot : slotInfos)
            if ("available".equals(slot.status) && PublicBookingNotice.allowed(slot.start, settings.leadHours, now)) available.add(slot);
        if (!applyDrip)
        {
            for (SlotInfo slot : available) releasedSlots.add(toPublicSlot(slot, practitionerId, settings.leadHours));
            return releasedSlots;
        }
        for (SlotInfo slot : toSlotInfos(rawDay.get("dripBoundarySlots")))
            if ("available".equals(slot.status) && PublicBookingNotice.allowed(slot.start, settings.leadHours, now)) available.add(slot);
        available.sort((left, right) -> left.start.compareTo(right.start));
        List<ReleaseWindow> work = timeRanges(rawDay.get("workingBlocks"));
        List<ReleaseWindow> bookings = timeRanges(rawDay.get("bookingRanges"));
        if (!rawDay.containsKey("workingBlocks"))
        {
            // Compatibility for older schedule providers; production supplies
            // explicit configured blocks and actual appointment boundaries.
            for (List<SlotInfo> block : splitWorkingBlocks(slotInfos, resolvedStep))
            {
                work.add(new ReleaseWindow(block.get(0).start, block.get(block.size() - 1).end));
                for (SlotInfo slot : block)
                    if ("booked".equals(slot.status)) bookings.add(new ReleaseWindow(slot.start, slot.start.plusMinutes(resolvedStep)));
            }
        }
        List<SlotInfo> selected = new ArrayList<>();
        for (ReleaseWindow block : work)
        {
            List<SlotInfo> blockSelection = new ArrayList<>();
            selectBlockSlots(block, bookings, available, settings.dripMinutes, blockSelection);
            for (SlotInfo slot : blockSelection)
                if (selected.stream().noneMatch(existing -> existing.start.equals(slot.start))) selected.add(slot);
        }
        selected.sort((left, right) -> left.start.compareTo(right.start));
        for (SlotInfo slot : selected) releasedSlots.add(toPublicSlot(slot, practitionerId, settings.leadHours));
        return releasedSlots;
    }

    private List<ReleaseWindow> timeRanges(Object raw)
    {
        List<ReleaseWindow> ranges = new ArrayList<>();
        for (Map<String, Object> item : toMapList(raw))
        {
            LocalDateTime start = parseDateTime(trim(item.get("startTime")));
            LocalDateTime end = parseDateTime(trim(item.get("endTime")));
            if (start != null && end != null && end.isAfter(start)) ranges.add(new ReleaseWindow(start, end));
        }
        ranges.sort((left, right) -> left.start.compareTo(right.start));
        return ranges;
    }

    private void selectBlockSlots(ReleaseWindow block, List<ReleaseWindow> bookings,
            List<SlotInfo> available, int dripMinutes, List<SlotInfo> selected)
    {
        List<ReleaseWindow> occupied = new ArrayList<>();
        for (ReleaseWindow booking : bookings)
        {
            if (!booking.start.isBefore(block.end) || !booking.end.isAfter(block.start)) continue;
            LocalDateTime start = booking.start.isBefore(block.start) ? block.start : booking.start;
            LocalDateTime end = booking.end.isAfter(block.end) ? block.end : booking.end;
            if (!occupied.isEmpty() && !start.isAfter(occupied.get(occupied.size() - 1).end))
            {
                ReleaseWindow previous = occupied.remove(occupied.size() - 1);
                occupied.add(new ReleaseWindow(previous.start, end.isAfter(previous.end) ? end : previous.end));
            }
            else occupied.add(new ReleaseWindow(start, end));
        }
        if (occupied.isEmpty())
        {
            List<SlotInfo> candidates = candidatesIn(block, available);
            if (!candidates.isEmpty()) addReleased(candidates.get(candidates.size() - 1), selected, dripMinutes);
            return;
        }
        List<SlotInfo> interior = new ArrayList<>();
        List<SlotInfo> exactFits = new ArrayList<>();
        for (int index = 1; index < occupied.size(); index++)
        {
            ReleaseWindow gap = new ReleaseWindow(occupied.get(index - 1).end, occupied.get(index).start);
            List<SlotInfo> candidates = candidatesIn(gap, available);
            if (candidates.isEmpty()) continue;
            SlotInfo first = candidates.get(0);
            if (first.start.equals(gap.start) && first.end.equals(gap.end)) exactFits.add(first);
            addReleased(candidates.get(0), interior, dripMinutes);
            addReleased(candidates.get(candidates.size() - 1), interior, dripMinutes);
        }
        if (!interior.isEmpty())
        {
            selected.addAll(exactFits.isEmpty() ? interior : exactFits);
            return;
        }
        LocalDateTime firstStart = occupied.get(0).start;
        LocalDateTime lastEnd = occupied.get(occupied.size() - 1).end;
        List<SlotInfo> before = candidatesIn(new ReleaseWindow(block.start, firstStart), available);
        List<SlotInfo> after = candidatesIn(new ReleaseWindow(lastEnd, block.end), available);
        SlotInfo previous = before.isEmpty() ? null : before.get(before.size() - 1);
        if (previous != null && previous.end.equals(firstStart)) addReleased(previous, selected, dripMinutes);
        if (!after.isEmpty() && after.get(0).start.equals(lastEnd)) addReleased(after.get(0), selected, dripMinutes);
        if (selected.isEmpty())
        {
            // Room occupancy can prevent both adjacent starts. Work back from closing.
            if (!after.isEmpty()) selected.add(after.get(after.size() - 1));
            else if (previous != null) selected.add(previous);
        }
    }

    private List<SlotInfo> candidatesIn(ReleaseWindow window, List<SlotInfo> available)
    {
        List<SlotInfo> candidates = new ArrayList<>();
        for (SlotInfo slot : available)
            if (!slot.start.isBefore(window.start) && !slot.end.isAfter(window.end)) candidates.add(slot);
        return candidates;
    }

    private void addReleased(SlotInfo candidate, List<SlotInfo> selected, int dripMinutes)
    {
        long duration = Duration.between(candidate.start, candidate.end).toMinutes();
        for (SlotInfo existing : selected)
        {
            if (candidate.start.equals(existing.start)) return;
            if (candidate.start.isBefore(existing.end) && candidate.end.isAfter(existing.start)) return;
            // A 60-minute release is not two adjacent 30-minute choices. Distinct
            // openings separated by occupied time still remain selectable.
            if (duration < dripMinutes && (candidate.start.equals(existing.end) || candidate.end.equals(existing.start))) return;
        }
        selected.add(candidate);
    }

    private List<List<SlotInfo>> splitWorkingBlocks(List<SlotInfo> slotInfos, int slotStepMinutes)
    {
        List<List<SlotInfo>> blocks = new ArrayList<>();
        List<SlotInfo> currentBlock = new ArrayList<>();
        SlotInfo previous = null;

        for (SlotInfo slot : slotInfos)
        {
            if (slot == null || "off".equals(slot.status))
            {
                if (!currentBlock.isEmpty())
                {
                    blocks.add(currentBlock);
                    currentBlock = new ArrayList<>();
                }
                previous = null;
                continue;
            }

            if (previous != null)
            {
                long diffMinutes = Duration.between(previous.start, slot.start).toMinutes();
                if (diffMinutes != slotStepMinutes)
                {
                    if (!currentBlock.isEmpty())
                    {
                        blocks.add(currentBlock);
                    }
                    currentBlock = new ArrayList<>();
                }
            }

            currentBlock.add(slot);
            previous = slot;
        }

        if (!currentBlock.isEmpty())
        {
            blocks.add(currentBlock);
        }
        return blocks;
    }

    private Map<String, Object> toPublicSlot(SlotInfo slot, String practitionerId, int leadHours)
    {
        Map<String, Object> result = new LinkedHashMap<>();
        result.put("time", slot.start.toLocalTime().format(TIME_LABEL));
        result.put("date", slot.start.toLocalDate().toString());
        result.put("startTime", formatDateTime(slot.start));
        result.put("bookingCutoffMs", PublicBookingNotice.deadline(slot.start, leadHours).toEpochMilli());
        result.put("endTime", formatDateTime(slot.end));
        result.put("available", true);
        result.put("status", "available");
        result.put("state", "bookable");
        result.put("roomId", slot.roomId);
        result.put("assignedPractitionerId", practitionerId);
        result.put("availablePractitionerIds", new ArrayList<>(Collections.singletonList(practitionerId)));
        result.put("availableCount", 1);
        return result;
    }

    private void mergePractitionerWeek(Map<LocalDate, Map<String, Object>> mergedWeek, List<Map<String, Object>> practitionerDays)
    {
        for (Map<String, Object> practitionerDay : practitionerDays)
        {
            LocalDate day = parseDate(trim(practitionerDay.get("date")));
            if (day == null || !mergedWeek.containsKey(day))
            {
                continue;
            }
            Map<String, Object> targetDay = mergedWeek.get(day);
            List<Map<String, Object>> targetSlots = toMapList(targetDay.get("slots"));
            List<Map<String, Object>> sourceSlots = toMapList(practitionerDay.get("slots"));

            for (Map<String, Object> sourceSlot : sourceSlots)
            {
                Map<String, Object> targetSlot = findMergedSlot(
                        targetSlots,
                        trim(sourceSlot.get("startTime")),
                        trim(sourceSlot.get("endTime")));
                if (targetSlot == null)
                {
                    Map<String, Object> copy = new LinkedHashMap<>(sourceSlot);
                    targetSlots.add(copy);
                    continue;
                }

                Set<String> practitionerIds = new LinkedHashSet<>(toStringList(targetSlot.get("availablePractitionerIds")));
                practitionerIds.addAll(toStringList(sourceSlot.get("availablePractitionerIds")));
                targetSlot.put("availablePractitionerIds", new ArrayList<>(practitionerIds));
                targetSlot.put("availableCount", practitionerIds.size());
                if (trim(targetSlot.get("assignedPractitionerId")) == null)
                {
                    targetSlot.put("assignedPractitionerId", trim(sourceSlot.get("assignedPractitionerId")));
                }
                if (trim(targetSlot.get("roomId")) == null)
                {
                    targetSlot.put("roomId", trim(sourceSlot.get("roomId")));
                }
            }

            targetSlots.sort((left, right) -> trim(left.get("startTime")).compareTo(trim(right.get("startTime"))));
            targetDay.put("slots", targetSlots);
            targetDay.put("availableCount", targetSlots.size());
            targetDay.put("releaseMode", resolveMergedReleaseMode(
                    trim(targetDay.get("releaseMode")),
                    trim(practitionerDay.get("releaseMode"))));
        }
    }

    private String resolveMergedReleaseMode(String current, String incoming)
    {
        if ("drip".equals(current) || "drip".equals(incoming))
        {
            return "drip";
        }
        return incoming != null ? incoming : current;
    }

    private Map<String, Object> findMergedSlot(List<Map<String, Object>> slots, String startTime, String endTime)
    {
        for (Map<String, Object> slot : slots)
        {
            if (startTime.equals(trim(slot.get("startTime"))) && endTime.equals(trim(slot.get("endTime"))))
            {
                return slot;
            }
        }
        return null;
    }

    private Map<LocalDate, Map<String, Object>> initPublicWeek(LocalDate weekStart)
    {
        Map<LocalDate, Map<String, Object>> weekDays = new LinkedHashMap<>();
        for (int offset = 0; offset < 7; offset++)
        {
            LocalDate day = weekStart.plusDays(offset);
            Map<String, Object> dayResult = new LinkedHashMap<>();
            dayResult.put("date", day.toString());
            dayResult.put("weekday", day.getDayOfWeek().name().toLowerCase());
            dayResult.put("slots", new ArrayList<>());
            dayResult.put("availableCount", 0);
            dayResult.put("releaseMode", "full");
            weekDays.put(day, dayResult);
        }
        return weekDays;
    }

    private List<Map<String, Object>> finalizeMergedWeek(Map<LocalDate, Map<String, Object>> weekDays)
    {
        List<Map<String, Object>> days = new ArrayList<>();
        for (Map<String, Object> day : weekDays.values())
        {
            List<Map<String, Object>> slots = toMapList(day.get("slots"));
            slots.sort((left, right) -> trim(left.get("startTime")).compareTo(trim(right.get("startTime"))));
            day.put("slots", slots);
            day.put("availableCount", slots.size());
            days.add(day);
        }
        return days;
    }

    private List<SlotInfo> toSlotInfos(Object rawSlots)
    {
        List<SlotInfo> slots = new ArrayList<>();
        for (Map<String, Object> rawSlot : toMapList(rawSlots))
        {
            LocalDateTime start = parseDateTime(trim(rawSlot.get("startTime")));
            LocalDateTime end = parseDateTime(trim(rawSlot.get("endTime")));
            if (start == null || end == null)
            {
                continue;
            }
            slots.add(new SlotInfo(
                    start,
                    end,
                    trim(rawSlot.get("status")),
                    trim(rawSlot.get("roomId"))));
        }
        slots.sort((left, right) -> left.start.compareTo(right.start));
        return slots;
    }

    private List<Map<String, Object>> buildPractitioners()
    {
        List<Map<String, Object>> practitioners = new ArrayList<>();
        for (Long userId : userMapper.selectActiveUserIds())
        {
            if (userId == null || userId < 1L)
            {
                continue;
            }
            SysUser user = userMapper.selectUserById(userId);
            if (user == null || !"0".equals(user.getStatus()) || !hasPractitionerRole(user))
            {
                continue;
            }
            JSONObject profile = parseProfile(user.getRemark());
            Map<String, Object> item = new LinkedHashMap<>();
            item.put("id", String.valueOf(user.getUserId()));
            item.put("name", user.getNickName());
            item.put("serviceKeys", sanitizeStringList(profile.get("serviceKeys")));
            item.put("practitionerSortOrder", sanitizeInteger(profile.get("practitionerSortOrder")));
            item.put("workingHours", profile.get("workingHours"));
            item.put("dripEnabled", profile.getBooleanValue("dripEnabled", true));
            practitioners.add(item);
        }
        practitioners.sort((left, right) -> {
            Integer leftOrder = (Integer) left.get("practitionerSortOrder");
            Integer rightOrder = (Integer) right.get("practitionerSortOrder");
            int resolvedLeft = leftOrder != null ? leftOrder : Integer.MAX_VALUE;
            int resolvedRight = rightOrder != null ? rightOrder : Integer.MAX_VALUE;
            if (resolvedLeft != resolvedRight)
            {
                return Integer.compare(resolvedLeft, resolvedRight);
            }
            return String.valueOf(left.get("name")).compareTo(String.valueOf(right.get("name")));
        });
        return practitioners;
    }

    private List<Map<String, Object>> filterPractitionersForService(List<Map<String, Object>> practitioners, String serviceType)
    {
        List<Map<String, Object>> filtered = new ArrayList<>();
        for (Map<String, Object> practitioner : practitioners)
        {
            List<String> serviceKeys = toStringList(practitioner.get("serviceKeys"));
            if (serviceKeys.isEmpty() || serviceKeys.contains(serviceType))
            {
                filtered.add(practitioner);
            }
        }
        return filtered;
    }

    private void requirePractitioner(List<Map<String, Object>> practitioners, String practitionerId)
    {
        for (Map<String, Object> practitioner : practitioners)
        {
            if (practitionerId.equals(trim(practitioner.get("id"))))
            {
                return;
            }
        }
        throw new ServiceException("practitioner not found");
    }

    private boolean resolvePractitionerDripEnabled(List<Map<String, Object>> practitioners, String practitionerId)
    {
        for (Map<String, Object> practitioner : practitioners)
        {
            if (practitionerId.equals(trim(practitioner.get("id"))))
            {
                Object value = practitioner.get("dripEnabled");
                return value == null || Boolean.TRUE.equals(value);
            }
        }
        return true;
    }

    private List<Map<String, Object>> buildRooms()
    {
        List<Map<String, Object>> rooms = new ArrayList<>();
        for (TcmRoom room : roomService.selectTcmRoomList(new TcmRoom()))
        {
            if (room == null || room.getId() == null || room.getId().trim().isEmpty())
            {
                continue;
            }
            if (room.getIsActive() != null && room.getIsActive() != 1)
            {
                continue;
            }
            Map<String, Object> item = new LinkedHashMap<>(PayloadUtils.flattenRoom(room));
            rooms.add(item);
        }
        rooms.sort((left, right) -> String.valueOf(left.get("name")).compareTo(String.valueOf(right.get("name"))));
        return rooms;
    }

    private PublicBookingSettings loadPublicBookingSettings()
    {
        return new PublicBookingSettings(
                resolveSettingInt("publicBookingAdvanceDays", DEFAULT_PUBLIC_ADVANCE_DAYS, 1),
                resolveSettingInt("publicBookingDripWindowDays", DEFAULT_PUBLIC_DRIP_WINDOW_DAYS, 1),
                resolveSettingInt("publicBookingDripMinutes", DEFAULT_PUBLIC_DRIP_MINUTES, MIN_RELEASE_MINUTES),
                PublicBookingNotice.hours(clinicSettingMapper));
    }

    private int resolveSettingInt(String key, int fallback, int minimum)
    {
        TcmClinicSetting setting = clinicSettingMapper.selectSettingByKey(key);
        if (setting == null || setting.getSettingValue() == null)
        {
            return fallback;
        }
        try
        {
            return Math.max(minimum, Integer.parseInt(setting.getSettingValue().trim()));
        }
        catch (Exception e)
        {
            return fallback;
        }
    }

    private Map<String, Object> flattenPublicBookingSettings(PublicBookingSettings settings)
    {
        Map<String, Object> result = new LinkedHashMap<>();
        result.put("advanceDays", settings.advanceDays);
        result.put("dripWindowDays", settings.dripWindowDays);
        result.put("dripMinutes", settings.dripMinutes);
        result.put("leadHours", settings.leadHours);
        return result;
    }

    private boolean shouldApplyDrip(LocalDate day, PublicBookingSettings settings, LocalDate today)
    {
        long daysFromToday = Duration.between(today.atStartOfDay(), day.atStartOfDay()).toDays();
        return daysFromToday >= 0 && daysFromToday < settings.dripWindowDays;
    }

    private Map<String, Object> normalizePublicBookingIntake(Map<String, Object> body)
    {
        Map<String, Object> normalized = new LinkedHashMap<>();
        if (body == null)
        {
            return normalized;
        }
        Object rawIntake = body.get("intakeFormData");
        if (rawIntake instanceof Map<?, ?>)
        {
            Map<?, ?> intakeMap = (Map<?, ?>) rawIntake;
            putIfHasText(normalized, "chiefComplaint", intakeMap.get("chiefComplaint"));
            putIfHasText(normalized, "allergies", intakeMap.get("allergies"));
            putIfHasText(normalized, "currentMedications", intakeMap.get("currentMedications"));
            putIfHasText(normalized, "medicalHistory", intakeMap.get("medicalHistory"));
        }
        String notes = trim(body.get("notes"));
        if (notes != null && !notes.isEmpty())
        {
            normalized.put("additionalNotes", notes);
        }
        return normalized;
    }

    private void putIfHasText(Map<String, Object> target, String key, Object value)
    {
        String text = trim(value);
        if (text != null && !text.isEmpty())
        {
            target.put(key, text);
        }
    }

    private String resolveScheduleAnchor(String date, String weekStart)
    {
        String anchor = weekStart != null && !weekStart.trim().isEmpty() ? weekStart.trim() : trim(date);
        if (anchor == null || anchor.isEmpty())
        {
            throw new ServiceException("date or weekStart is required");
        }
        return anchor;
    }

    private String resolvePatientName(String firstName, String lastName, String patientName)
    {
        String joined = TcmPatient.displayName(firstName, lastName);
        if (!joined.isEmpty())
        {
            return joined;
        }
        return requireText(patientName, "patientName");
    }

    // The production application has one controller instance. Keep lookup and insert together
    // so simultaneous bookings for the same person cannot create separate patient records.
    private synchronized TcmPatient findOrCreatePatient(String patientName, String firstName, String lastName, String phone, String email)
    {
        TcmPatient match = null;
        NameMatch best = NameMatch.NONE;
        for (TcmPatient patient : patientService.selectTcmPatientList(new TcmPatient()))
        {
            if (patient == null || hasText(patient.getDeletedAt()) || hasText(patient.getMergedInto())
                    || Integer.valueOf(0).equals(patient.getIsActive()))
            {
                continue;
            }
            // Retain compatibility with old phone-only booking clients. A supplied email
            // must never be bypassed by a shared household phone number.
            NameMatch strength = matchPatientName(patient, patientName, firstName, lastName, email);
            if (strength == NameMatch.NONE || !matchesPatientContact(patient, phone, email)) continue;
            if (strength.priority > best.priority)
            {
                best = strength;
                match = patient;
            }
            else if (strength.priority == best.priority)
            {
                // Two equally strong identities may have separate clinical histories.
                match = null;
            }
        }
        if (match != null)
        {
            TcmPatient current = patientMapper.selectTcmPatientByIdForUpdate(match.getId());
            if (current == null || hasText(current.getDeletedAt()) || hasText(current.getMergedInto())
                    || !Integer.valueOf(1).equals(current.getIsActive())
                    || matchPatientName(current, patientName, firstName, lastName, email) != best
                    || !matchesPatientContact(current, phone, email))
            {
                throw new ServiceException("Patient profile changed; please retry the booking.");
            }
            if (best == NameMatch.CONFIRMED_REVERSE)
            {
                String canonicalName = TcmPatient.displayName(current.getFirstName(), current.getLastName());
                return mergePatientContact(current, canonicalName, current.getFirstName(), current.getLastName(), phone, email);
            }
            return mergePatientContact(current, patientName, firstName, lastName, phone, email);
        }

        TcmPatient patient = new TcmPatient();
        patient.setId(java.util.UUID.randomUUID().toString());
        patient.setName(patientName);
        patient.setFirstName(firstName);
        patient.setLastName(lastName);
        patient.setEmail(email);
        patient.setPhone(phone);
        patient.setIsActive(1);
        patient.setConsentSigned(0);
        JSONObject payload = new JSONObject();
        if (email != null && !email.isEmpty())
        {
            payload.put("emails", java.util.Collections.singletonList(email));
        }
        patient.setPayload(payload.toJSONString());
        patientService.insertTcmPatient(patient);
        return patientService.selectTcmPatientById(patient.getId());
    }

    private boolean matchesPatientContact(TcmPatient patient, String phone, String email)
    {
        String primary = trim(patient.getEmail());
        if (!hasText(primary))
        {
            // Older imports may only have the primary address shown in the patients list.
            List<String> emails = sanitizeStringList(parseProfile(patient.getPayload()).get("emails"));
            if (!emails.isEmpty()) primary = emails.get(0);
        }
        return hasText(email) ? email.equalsIgnoreCase(primary)
                : !hasText(primary) && hasText(phone) && phone.equals(trim(patient.getPhone()));
    }

    private enum NameMatch
    {
        NONE(0), CONFIRMED_REVERSE(1), LEGACY(1), STRUCTURED(2);

        final int priority;

        NameMatch(int priority)
        {
            this.priority = priority;
        }
    }

    private NameMatch matchPatientName(TcmPatient patient, String patientName, String firstName, String lastName, String email)
    {
        String storedFirst = normalizedName(patient.getFirstName());
        String storedLast = normalizedName(patient.getLastName());
        String first = normalizedName(firstName);
        String last = normalizedName(lastName);
        if (first.isEmpty() && last.isEmpty())
        {
            // Legacy clients without named fields submitted surname first.
            if (!storedFirst.isEmpty() || !storedLast.isEmpty())
            {
                return normalizedName(patientName).equals((storedLast + " " + storedFirst).trim())
                        ? NameMatch.LEGACY : NameMatch.NONE;
            }
            return normalizedName(patientName).equals(normalizedName(patient.getName())) ? NameMatch.LEGACY : NameMatch.NONE;
        }
        // A known name part must agree in its own position, even in a household
        // with the same email and phone. Never silently swap structured fields.
        if ((!storedFirst.isEmpty() && !storedFirst.equals(first))
                || (!storedLast.isEmpty() && !storedLast.equals(last)))
        {
            if (BookingNameConfirmation.reversed(patient, first, last, email)
                    && BookingNameConfirmation.fingerprint(patient).equals(parseProfile(patient.getPayload()).get(BookingNameConfirmation.KEY)))
                return NameMatch.CONFIRMED_REVERSE;
            return NameMatch.NONE;
        }
        if (storedFirst.equals(first) && storedLast.equals(last))
        {
            return NameMatch.STRUCTURED;
        }
        // A legacy import with missing parts must also match the whole display name.
        String storedName = normalizedName(patient.getName());
        return !storedName.isEmpty() && (storedName.equals((first + " " + last).trim())
                || storedName.equals((last + " " + first).trim())) ? NameMatch.LEGACY : NameMatch.NONE;
    }

    private String normalizedName(String name)
    {
        return BookingNameConfirmation.normalizedName(name);
    }

    private boolean hasText(String value)
    {
        return value != null && !value.trim().isEmpty();
    }

    private TcmPatient mergePatientContact(TcmPatient patient, String patientName, String firstName, String lastName, String phone, String email)
    {
        boolean changed = false;
        if (!hasText(firstName) && !hasText(lastName) && hasText(patient.getFirstName()) && hasText(patient.getLastName()))
        {
            patientName = TcmPatient.displayName(patient.getFirstName(), patient.getLastName());
        }
        if (patientName != null && !patientName.equals(trim(patient.getName())))
        {
            patient.setName(patientName);
            changed = true;
        }
        if (firstName != null && !firstName.isEmpty() && !firstName.equals(trim(patient.getFirstName())))
        {
            patient.setFirstName(firstName);
            changed = true;
        }
        if (lastName != null && !lastName.isEmpty() && !lastName.equals(trim(patient.getLastName())))
        {
            patient.setLastName(lastName);
            changed = true;
        }
        if (phone != null && !phone.isEmpty() && !phone.equals(trim(patient.getPhone())))
        {
            patient.setPhone(phone);
            changed = true;
        }
        if (email != null && !email.isEmpty() && !email.equalsIgnoreCase(trim(patient.getEmail())))
        {
            patient.setEmail(email);
            changed = true;
        }
        JSONObject payload = parseProfile(patient.getPayload());
        List<String> emails = sanitizeStringList(payload.get("emails"));
        if (hasText(email) && emails.stream().noneMatch(email::equalsIgnoreCase))
        {
            emails.add(email);
            payload.put("emails", emails);
            patient.setPayload(payload.toJSONString());
            changed = true;
        }
        if (changed)
        {
            patientService.updateTcmPatient(patient);
            return patientService.selectTcmPatientById(patient.getId());
        }
        return patient;
    }

    private boolean hasPractitionerRole(SysUser user)
    {
        if (user == null || user.getRoles() == null)
        {
            return false;
        }
        for (SysRole role : user.getRoles())
        {
            if (role == null || role.getRoleKey() == null)
            {
                continue;
            }
            String roleKey = role.getRoleKey().trim().toLowerCase();
            if ("practitioner".equals(roleKey) || "doctor".equals(roleKey))
            {
                return true;
            }
        }
        return false;
    }

    private JSONObject parseProfile(String remark)
    {
        try
        {
            JSONObject profile = remark == null || remark.trim().isEmpty() ? null : JSON.parseObject(remark);
            return profile == null ? new JSONObject() : profile;
        }
        catch (Exception e)
        {
            return new JSONObject();
        }
    }

    private List<String> sanitizeStringList(Object value)
    {
        List<String> items = new ArrayList<>();
        if (!(value instanceof List<?>))
        {
            return items;
        }
        for (Object item : (List<?>) value)
        {
            if (item == null)
            {
                continue;
            }
            String normalized = String.valueOf(item).trim();
            if (!normalized.isEmpty() && !items.contains(normalized))
            {
                items.add(normalized);
            }
        }
        return items;
    }

    private Integer sanitizeInteger(Object value)
    {
        if (value == null)
        {
            return null;
        }
        try
        {
            return Integer.parseInt(String.valueOf(value).trim());
        }
        catch (Exception e)
        {
            return null;
        }
    }

    private String requireText(Object value, String fieldName)
    {
        String text = trim(value);
        if (text == null || text.isEmpty())
        {
            throw new ServiceException(fieldName + " is required");
        }
        return text;
    }

    private String trim(Object value)
    {
        return value == null ? null : String.valueOf(value).trim();
    }

    private LocalDate parseDate(String value)
    {
        if (value == null || value.trim().isEmpty())
        {
            return null;
        }
        try
        {
            return LocalDate.parse(value.trim());
        }
        catch (Exception e)
        {
            return null;
        }
    }

    private LocalDateTime parseBookingTime(String value)
    {
        if (value == null) return null;
        try
        {
            TemporalAccessor parsed = DateTimeFormatter.ISO_DATE_TIME.parseBest(value.replace(' ', 'T'),
                    ZonedDateTime::from, LocalDateTime::from);
            if (parsed instanceof ZonedDateTime)
                return ((ZonedDateTime) parsed).withZoneSameInstant(PublicBookingNotice.CLINIC_ZONE).toLocalDateTime();
            return (LocalDateTime) parsed;
        }
        catch (DateTimeParseException e)
        {
            return null;
        }
    }

    private LocalDateTime parseDateTime(String value)
    {
        if (value == null || value.trim().isEmpty())
        {
            return null;
        }
        try
        {
            return LocalDateTime.parse(value.trim(), MYSQL_DATETIME);
        }
        catch (Exception e)
        {
            return null;
        }
    }

    private String formatDateTime(LocalDateTime value)
    {
        return value.format(MYSQL_DATETIME);
    }

    @SuppressWarnings("unchecked")
    private List<Map<String, Object>> toMapList(Object value)
    {
        List<Map<String, Object>> list = new ArrayList<>();
        if (!(value instanceof List<?>))
        {
            return list;
        }
        for (Object item : (List<?>) value)
        {
            if (item instanceof Map<?, ?>)
            {
                list.add((Map<String, Object>) item);
            }
        }
        return list;
    }

    private List<String> toStringList(Object value)
    {
        List<String> list = new ArrayList<>();
        if (!(value instanceof List<?>))
        {
            return list;
        }
        for (Object item : (List<?>) value)
        {
            String text = trim(item);
            if (text != null && !text.isEmpty() && !list.contains(text))
            {
                list.add(text);
            }
        }
        return list;
    }

    private int parsePositiveInt(Object value, int fallback)
    {
        if (value == null)
        {
            return fallback;
        }
        try
        {
            return Math.max(MIN_RELEASE_MINUTES, Integer.parseInt(String.valueOf(value).trim()));
        }
        catch (Exception e)
        {
            return fallback;
        }
    }

    private static final class PublicBookingSettings
    {
        private final int advanceDays;
        private final int dripWindowDays;
        private final int dripMinutes;
        private final int leadHours;

        private PublicBookingSettings(int advanceDays, int dripWindowDays, int dripMinutes, int leadHours)
        {
            this.advanceDays = advanceDays;
            this.dripWindowDays = dripWindowDays;
            this.dripMinutes = dripMinutes;
            this.leadHours = leadHours;
        }
    }

    private static final class SlotInfo
    {
        private final LocalDateTime start;
        private final LocalDateTime end;
        private final String status;
        private final String roomId;

        private SlotInfo(LocalDateTime start, LocalDateTime end, String status, String roomId)
        {
            this.start = start;
            this.end = end;
            this.status = status != null ? status : "";
            this.roomId = roomId;
        }
    }

    private static final class ReleaseWindow
    {
        private final LocalDateTime start;
        private final LocalDateTime end;

        private ReleaseWindow(LocalDateTime start, LocalDateTime end)
        {
            this.start = start;
            this.end = end;
        }
    }
}
