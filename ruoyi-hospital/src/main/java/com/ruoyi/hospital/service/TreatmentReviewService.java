package com.ruoyi.hospital.service;

import java.time.LocalDate;
import java.time.format.DateTimeParseException;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.function.Predicate;
import java.util.stream.Collectors;
import org.springframework.stereotype.Service;
import com.ruoyi.common.exception.ServiceException;
import com.ruoyi.hospital.domain.TcmAppointment;
import com.ruoyi.hospital.domain.TcmConsultation;
import com.ruoyi.hospital.domain.TcmPatient;
import com.ruoyi.hospital.mapper.TcmAppointmentMapper;
import com.ruoyi.hospital.mapper.TcmConsultationMapper;
import com.ruoyi.hospital.mapper.TcmPatientMapper;
import com.ruoyi.hospital.utils.PayloadUtils;
import com.ruoyi.hospital.utils.PrivacyUtils;

@Service
public class TreatmentReviewService
{
    private final TcmConsultationMapper consultations;
    private final ITcmConsultationService consultationService;
    private final TcmPatientMapper patients;
    private final TcmAppointmentMapper appointments;

    public TreatmentReviewService(TcmConsultationMapper consultations, ITcmConsultationService consultationService,
            TcmPatientMapper patients, TcmAppointmentMapper appointments)
    {
        this.consultations = consultations;
        this.consultationService = consultationService;
        this.patients = patients;
        this.appointments = appointments;
    }

    private TcmConsultation patientFilter(String patientId)
    {
        TcmConsultation filter = new TcmConsultation();
        filter.setPatientId(patientId);
        return filter;
    }

    private Predicate<TcmConsultation> visibility(String patientId, List<TcmConsultation> history)
    {
        if (PrivacyUtils.isAdmin()) return visit -> true;
        TcmPatient patient = patients.selectTcmPatientById(patientId);
        TcmAppointment filter = new TcmAppointment();
        filter.setPatientId(patientId);
        List<TcmAppointment> patientAppointments = appointments.selectTcmAppointmentList(filter);
        if (!PrivacyUtils.canAccessPatient(patient, history, patientAppointments)) return visit -> false;
        return visit -> PrivacyUtils.canViewClinicalConsultation(visit, patient, patientAppointments);
    }

    public List<TcmConsultation> patientHistory(String patientId)
    {
        List<TcmConsultation> history = consultationService.selectTcmConsultationList(patientFilter(patientId));
        return history.stream().filter(visibility(patientId, history)).collect(Collectors.toList());
    }

    public Map<String, String> review(String patientId, String id, String date)
    {
        List<TcmConsultation> history = consultations.selectTcmConsultationList(patientFilter(patientId));
        return resolve(history, patientId, id, date, visibility(patientId, history));
    }

    // Feedback belongs to the immediately preceding visit, including when that chart is signed.
    // Check access after locating the neighbours, so a hidden visit cannot link two unrelated notes.
    static Map<String, String> resolve(List<TcmConsultation> records, String patientId, String id,
            String date, Predicate<TcmConsultation> visible)
    {
        String anchorDate = day(date);
        try
        {
            LocalDate.parse(anchorDate);
        }
        catch (DateTimeParseException | NullPointerException e)
        {
            throw new ServiceException("Invalid consultation date");
        }
        List<TcmConsultation> visits = records.stream()
                .filter(v -> patientId.equals(v.getPatientId()) && v.getDeletedAt() == null && v.getConsultDate() != null)
                .collect(Collectors.toCollection(ArrayList::new));
        TcmConsultation anchor = new TcmConsultation();
        if (id != null)
        {
            TcmConsultation saved = visits.stream().filter(v -> id.equals(v.getId()) && visible.test(v))
                    .findFirst().orElseThrow(() -> new ServiceException("consultation not found"));
            visits.remove(saved);
            anchor.setId(saved.getId());
            anchor.setCreateTime(saved.getCreateTime());
        }
        anchor.setConsultDate(anchorDate);
        visits.add(anchor);
        visits.sort(Comparator.comparing((TcmConsultation v) -> day(v.getConsultDate()))
                .thenComparingInt(v -> v == anchor && id == null ? 1 : 0)
                .thenComparing(TcmConsultation::getCreateTime, Comparator.nullsFirst(Comparator.naturalOrder()))
                .thenComparing(TcmConsultation::getId, Comparator.nullsFirst(Comparator.naturalOrder())));
        int index = visits.indexOf(anchor);
        Map<String, String> result = new HashMap<>();
        if (index > 0 && visible.test(visits.get(index - 1)))
        {
            TcmConsultation previous = visits.get(index - 1);
            result.put("previousDate", previous.getConsultDate());
            result.put("previousPrognosis", text(previous, "prognosis"));
        }
        if (id != null && index + 1 < visits.size() && visible.test(visits.get(index + 1)))
        {
            result.put("currentFeedback", text(visits.get(index + 1), "previousPrognosisReview"));
        }
        return result;
    }

    private static String day(String date)
    {
        if (date != null && date.length() > 10 && (date.charAt(10) == ' ' || date.charAt(10) == 'T'))
            return date.substring(0, 10);
        return date;
    }

    private static String text(TcmConsultation consultation, String key)
    {
        Object value = PayloadUtils.flatten(consultation).get(key);
        return value == null ? "" : value.toString();
    }
}
