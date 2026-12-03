package com.ruoyi.hospital.controller;

import com.ruoyi.hospital.util.BookingNameConfirmation;

import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.io.UnsupportedEncodingException;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PatchMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import com.ruoyi.common.exception.ServiceException;
import com.ruoyi.common.utils.SecurityUtils;
import com.ruoyi.common.utils.StringUtils;
import com.ruoyi.framework.config.ServerConfig;
import com.ruoyi.hospital.domain.TcmAppointment;
import com.ruoyi.hospital.domain.TcmClinicSetting;
import com.ruoyi.hospital.domain.TcmConsultation;
import com.ruoyi.hospital.domain.TcmPatient;
import com.ruoyi.hospital.mapper.TcmClinicSettingMapper;
import com.ruoyi.hospital.service.ITcmAppointmentService;
import com.ruoyi.hospital.service.ITcmAuditLogService;
import com.ruoyi.hospital.service.ITcmConsultationService;
import com.ruoyi.hospital.service.ITcmEmailService;
import com.ruoyi.hospital.service.ITcmPatientService;
import com.ruoyi.hospital.utils.PayloadUtils;
import com.ruoyi.hospital.utils.PrivacyUtils;

@RestController
@RequestMapping("/api/patients")
public class TcmPatientController
{
    private static final String DEFAULT_CLINIC_NAME = "OTCM Acupuncture Clinic";
    // Maintained by the dedicated signing/intake workflows, never by profile edits.
    private static final Set<String> PATIENT_WORKFLOW_FIELDS = Set.of(
            "consentSigned", "consentSignedAt", "consentSignedBy", "consentToken", "consentTokenExpires",
            "consentSignatureName", "consentVersion", "consentDocumentTitle", "consentDocumentSections",
            "consentSectionAcknowledgements", "consentSectionKeys", "consentPdfPath", "consentPdfUrl",
            "consentPdfGeneratedAt", "intakeToken", "intakeTokenExpires", "latestIntakeFormData",
            "latestIntakeSubmittedAt", "latestIntakeSource", "latestIntakeCompleted", "latestIntakeAppointmentId",
            "intakeHistoryAndMedicationSummary", BookingNameConfirmation.KEY);

    @Autowired
    private ITcmPatientService patientService;

    @Autowired
    private ITcmConsultationService consultationService;

    @Autowired
    private ITcmAppointmentService appointmentService;

    @Autowired
    private ITcmAuditLogService auditLogService;

    @Autowired
    private ITcmEmailService emailService;

    @Autowired
    private ServerConfig serverConfig;

    @Autowired
    private TcmClinicSettingMapper clinicSettingMapper;

    @Value("${public.app-base-url:${PUBLIC_APP_BASE_URL:http://127.0.0.1:5173}}")
    private String publicAppBaseUrl;

    @PreAuthorize("@ss.hasAnyRoles('admin,practitioner,apprentice')")
    @GetMapping("")
    public List<Map<String, Object>> list()
    {
        List<TcmPatient> patients = patientService.selectTcmPatientList(new TcmPatient());
        if (PrivacyUtils.isAdmin())
        {
            return flattenPatientsForCurrentRole(patients);
        }
        List<TcmConsultation> consultations = consultationService.selectTcmConsultationList(new TcmConsultation());
        List<TcmAppointment> appointments = appointmentService.selectTcmAppointmentList(new TcmAppointment());
        return flattenPatientsForCurrentRole(PrivacyUtils.filterPatients(patients, consultations, appointments));
    }

    @PreAuthorize("@ss.hasAnyRoles('admin,practitioner,apprentice')")
    @GetMapping(value = "", headers = "X-List-Preview=first")
    public Map<String, Object> firstPage()
    {
        TcmPatient query = new TcmPatient();
        query.getParams().put("firstPage", true);
        return ClinicalListFirstPage.read(() -> patientService.selectTcmPatientList(query), patients -> {
            if (PrivacyUtils.isAdmin()) return flattenPatientsForCurrentRole(patients);
            List<String> ids = patients.stream().map(TcmPatient::getId).collect(java.util.stream.Collectors.toList());
            TcmConsultation consultQuery = new TcmConsultation();
            consultQuery.getParams().put("patientIds", ids);
            TcmAppointment appointmentQuery = new TcmAppointment();
            appointmentQuery.getParams().put("patientIds", ids);
            return flattenPatientsForCurrentRole(PrivacyUtils.filterPatients(patients,
                    consultationService.selectTcmConsultationList(consultQuery),
                    appointmentService.selectTcmAppointmentList(appointmentQuery)));
        });
    }

    @PreAuthorize("@ss.hasAnyRoles('admin,practitioner,apprentice')")
    @GetMapping("/{id}")
    public Map<String, Object> get(@PathVariable String id)
    {
        TcmPatient patient = requirePatient(id);
        ensurePatientAccessible(patient);
        return flattenPatientForCurrentRole(patient);
    }

    @PreAuthorize("@ss.hasAnyRoles('admin,practitioner')")
    @PostMapping("")
    public Map<String, Object> create(@RequestBody Map<String, Object> body)
    {
        Map<String, Object> submitted = new LinkedHashMap<>(body);
        submitted.remove(BookingNameConfirmation.KEY);
        TcmPatient patient = PayloadUtils.toPatient(submitted);
        if (!PrivacyUtils.isAdmin()
                && PrivacyUtils.hasRole("practitioner")
                && (patient.getPractitionerId() == null || patient.getPractitionerId().trim().isEmpty()))
        {
            patient.setPractitionerId(String.valueOf(SecurityUtils.getUserId()));
        }
        patientService.insertTcmPatient(patient);
        TcmPatient created = requirePatient(patient.getId());
        auditLogService.log(
                "patient",
                created.getId(),
                created.getName(),
                "CREATE",
                String.valueOf(SecurityUtils.getUserId()),
                "create patient");
        return flattenPatientForCurrentRole(created);
    }

    @PreAuthorize("@ss.hasAnyRoles('admin,practitioner')")
    @PutMapping("/{id}")
    public Map<String, Object> update(@PathVariable String id, @RequestBody Map<String, Object> body)
    {
        TcmPatient existing = requirePatient(id);
        ensurePatientAccessible(existing);
        // Patient screens also send sparse edits (for example, only medical history).
        // Preserve fields absent from that request, including consent and intake data.
        Map<String, Object> changes = new LinkedHashMap<>(body);
        // A complete form may have been opened before a signature/intake submission.
        // Ignore stale workflow values even when the current record no longer has them.
        changes.keySet().removeAll(PATIENT_WORKFLOW_FIELDS);
        if (PrivacyUtils.shouldHidePatientContactForCurrentUser())
        {
            // Redacted edit forms initialize hidden contact inputs to empty defaults.
            // Those values must not replace contact data this role cannot see.
            PayloadUtils.redactPatientContact(changes);
        }
        changes.remove("contactHidden");
        Map<String, Object> merged = new LinkedHashMap<>(PayloadUtils.flatten(existing));
        merged.putAll(changes);
        TcmPatient patient = PayloadUtils.toPatient(merged);
        if (!changes.containsKey("emails"))
        {
            // A legacy payload email list must not replace the current primary email
            // during an unrelated edit or override an explicitly edited primary email.
            patient.setEmail(changes.containsKey("email")
                    ? (changes.get("email") == null ? null : String.valueOf(changes.get("email")))
                    : existing.getEmail());
        }
        if (!changes.containsKey("isActive")) patient.setIsActive(existing.getIsActive());
        if (!changes.containsKey("consentSigned")) patient.setConsentSigned(existing.getConsentSigned());
        patient.setId(id);
        patient.setConsentToken(existing.getConsentToken());
        patient.setConsentTokenExpires(existing.getConsentTokenExpires());
        if (!PrivacyUtils.isAdmin())
        {
            patient.setPractitionerId(existing.getPractitionerId());
        }
        patientService.updateTcmPatient(patient);
        TcmPatient updated = requirePatient(id);
        auditLogService.log(
                "patient",
                updated.getId(),
                updated.getName(),
                "UPDATE",
                String.valueOf(SecurityUtils.getUserId()),
                "update patient");
        return flattenPatientForCurrentRole(updated);
    }

    @PreAuthorize("@ss.hasRole('admin')")
    @PatchMapping("/{id}/delete")
    public Map<String, Object> softDelete(@PathVariable String id)
    {
        TcmPatient patient = patientService.softDeleteTcmPatient(id);
        auditLogService.log(
                "patient",
                patient.getId(),
                patient.getName(),
                "SOFT_DELETE",
                String.valueOf(SecurityUtils.getUserId()),
                "soft delete patient");
        return PayloadUtils.flatten(patient);
    }

    @PreAuthorize("@ss.hasRole('admin')")
    @PatchMapping("/{id}/restore")
    public Map<String, Object> restore(@PathVariable String id)
    {
        TcmPatient patient = patientService.restoreTcmPatient(id);
        auditLogService.log(
                "patient",
                patient.getId(),
                patient.getName(),
                "RESTORE",
                String.valueOf(SecurityUtils.getUserId()),
                "restore patient");
        return PayloadUtils.flatten(patient);
    }

    @PreAuthorize("@ss.hasRole('admin')")
    @DeleteMapping("/{id}")
    public Map<String, Object> hardDelete(@PathVariable String id)
    {
        TcmPatient patient = patientService.selectTcmPatientById(id);
        patientService.hardDeleteTcmPatient(id);
        auditLogService.log(
                "patient",
                id,
                patient != null ? patient.getName() : id,
                "DELETE",
                String.valueOf(SecurityUtils.getUserId()),
                "hard delete patient");
        Map<String, Object> result = new HashMap<>();
        result.put("success", true);
        return result;
    }

    @PreAuthorize("@ss.hasRole('admin')")
    @PostMapping("/{id}/merge")
    public Map<String, Object> merge(@PathVariable String id, @RequestBody Map<String, String> body)
    {
        String mergeId = body.get("mergeId");
        if (mergeId == null)
        {
            throw new ServiceException("mergeId is required");
        }
        TcmPatient keepPatient = requirePatient(id);
        TcmPatient mergePatient = requirePatient(mergeId);
        ensurePatientAccessible(keepPatient);
        ensurePatientAccessible(mergePatient);
        patientService.mergeTcmPatients(id, mergeId);
        auditLogService.log(
                "patient",
                id,
                keepPatient.getName(),
                "MERGE",
                String.valueOf(SecurityUtils.getUserId()),
                "merge patient " + mergePatient.getName());
        Map<String, Object> result = new HashMap<>();
        result.put("ok", true);
        return result;
    }

    @PreAuthorize("@ss.hasAnyRoles('admin,practitioner')")
    @PatchMapping("/{id}/consent")
    @Transactional(rollbackFor = Exception.class)
    public Map<String, Object> consent(
            @PathVariable String id,
            @RequestBody(required = false) Map<String, Object> body)
    {
        TcmPatient patient = requirePatient(id);
        ensurePatientAccessible(patient);
        String signatureName = body != null && body.get("signatureName") != null
                ? String.valueOf(body.get("signatureName"))
                : null;
        @SuppressWarnings("unchecked")
        Map<String, Object> sectionAcknowledgements = body != null
                && body.get("sectionAcknowledgements") instanceof Map<?, ?>
                ? (Map<String, Object>) body.get("sectionAcknowledgements")
                : null;
        TcmPatient updated = patientService.signConsent(id, signatureName, sectionAcknowledgements);
        auditLogService.log(
                "patient",
                updated.getId(),
                updated.getName(),
                "CONSENT",
                String.valueOf(SecurityUtils.getUserId()),
                "sign consent");
        return flattenPatientForCurrentRole(updated);
    }

    @PreAuthorize("@ss.hasAnyRoles('admin,practitioner')")
    @PostMapping("/{id}/consent/send")
    public Map<String, Object> sendConsentEmail(
            @PathVariable String id,
            @RequestBody(required = false) Map<String, Object> body)
    {
        TcmPatient patient = requirePatient(id);
        ensurePatientAccessible(patient);
        String toEmail = resolvePrimaryEmail(patient);
        if (toEmail == null || toEmail.trim().isEmpty())
        {
            throw new ServiceException("patient email is required");
        }

        // Record the attempt before rotating the link or performing irreversible SMTP delivery.
        auditLogService.log(
                "patient",
                patient.getId(),
                patient.getName(),
                "SEND_CONSENT",
                String.valueOf(SecurityUtils.getUserId()),
                "attempt to send consent email");

        String token = patientService.generateConsentToken(id);
        String clinicName = body != null && body.get("clinicName") != null
                ? String.valueOf(body.get("clinicName")).trim()
                : "";
        String appBaseUrl = resolvePublicBaseUrl(body);
        clinicName = normalizeClinicName(clinicName);

        String publicLink = buildConsentLink(token, appBaseUrl);
        Map<String, String> variables = buildPatientEmailVariables(patient, clinicName);
        variables.put("consentLink", publicLink);
        boolean sent = emailService.sendTemplateAndLog(
                toEmail,
                "consent",
                variables,
                null,
                null,
                "consent");

        Map<String, Object> result = new HashMap<>();
        result.put("sent", sent);
        result.put("message", sent ? "Consent email sent successfully" : "Consent email logged, but SMTP delivery failed");
        result.put("token", token);
        result.put("patientName", patient.getName());
        result.put("email", PrivacyUtils.shouldHidePatientContactForCurrentUser() ? "" : toEmail);
        result.put("publicLink", publicLink);
        return result;
    }

    @PreAuthorize("@ss.hasAnyRoles('admin,practitioner')")
    @PostMapping("/{id}/intake/send")
    public Map<String, Object> sendIntakeEmail(
            @PathVariable String id,
            @RequestBody(required = false) Map<String, Object> body)
    {
        TcmPatient patient = requirePatient(id);
        ensurePatientAccessible(patient);
        String toEmail = resolvePrimaryEmail(patient);
        if (toEmail == null || toEmail.trim().isEmpty())
        {
            throw new ServiceException("patient email is required");
        }

        // A failed audit must leave the previously issued intake link usable.
        auditLogService.log(
                "patient",
                patient.getId(),
                patient.getName(),
                "SEND_INTAKE",
                String.valueOf(SecurityUtils.getUserId()),
                "attempt to send intake email");

        String token = patientService.generateIntakeToken(id);
        String clinicName = body != null && body.get("clinicName") != null
                ? String.valueOf(body.get("clinicName")).trim()
                : "";
        String appBaseUrl = resolvePublicBaseUrl(body);
        clinicName = normalizeClinicName(clinicName);

        String publicLink = buildIntakeLink(token, appBaseUrl);
        Map<String, String> variables = buildPatientEmailVariables(patient, clinicName);
        variables.put("intakeLink", publicLink);
        boolean sent = emailService.sendTemplateAndLog(
                toEmail,
                "intake",
                variables,
                null,
                null,
                "intake");

        Map<String, Object> result = new HashMap<>();
        result.put("sent", sent);
        result.put("message", sent ? "Intake email sent successfully" : "Intake email logged, but SMTP delivery failed");
        result.put("token", token);
        result.put("patientName", patient.getName());
        result.put("email", PrivacyUtils.shouldHidePatientContactForCurrentUser() ? "" : toEmail);
        result.put("publicLink", publicLink);
        return result;
    }

    private TcmPatient requirePatient(String id)
    {
        TcmPatient patient = patientService.selectTcmPatientById(id);
        if (patient == null)
        {
            throw new ServiceException("patient not found");
        }
        return patient;
    }

    private void ensurePatientAccessible(TcmPatient patient)
    {
        if (PrivacyUtils.isAdmin()) return;
        TcmConsultation consultQuery = new TcmConsultation();
        consultQuery.setPatientId(patient.getId());
        TcmAppointment appointmentQuery = new TcmAppointment();
        appointmentQuery.setPatientId(patient.getId());
        List<TcmConsultation> consultations = consultationService.selectTcmConsultationList(consultQuery);
        List<TcmAppointment> appointments = appointmentService.selectTcmAppointmentList(appointmentQuery);
        if (!PrivacyUtils.canAccessPatient(patient, consultations, appointments))
        {
            throw new ServiceException("access denied");
        }
    }

    private List<Map<String, Object>> flattenPatientsForCurrentRole(List<TcmPatient> patients)
    {
        if (PrivacyUtils.hasRole("apprentice"))
        {
            return PayloadUtils.flattenPatientSummaries(patients);
        }
        if (PrivacyUtils.shouldHidePatientContactForCurrentUser())
        {
            return PayloadUtils.flattenPatientsWithoutContact(patients);
        }
        return PayloadUtils.flattenPatients(patients);
    }

    private Map<String, Object> flattenPatientForCurrentRole(TcmPatient patient)
    {
        if (PrivacyUtils.hasRole("apprentice"))
        {
            return PayloadUtils.flattenPatientSummary(patient);
        }
        if (PrivacyUtils.shouldHidePatientContactForCurrentUser())
        {
            return PayloadUtils.flattenPatientWithoutContact(patient);
        }
        return PayloadUtils.flatten(patient);
    }

    private String buildConsentLink(String token, String appBaseUrl)
    {
        return normalizePublicBaseUrl(appBaseUrl) + "consent/" + token;
    }

    private String buildIntakeLink(String token, String appBaseUrl)
    {
        return normalizePublicBaseUrl(appBaseUrl) + "intake/" + token;
    }

    private String normalizePublicBaseUrl(String appBaseUrl)
    {
        String baseUrl = appBaseUrl;
        if (baseUrl == null || baseUrl.trim().isEmpty())
        {
            baseUrl = publicAppBaseUrl;
        }
        if (baseUrl == null || baseUrl.trim().isEmpty())
        {
            baseUrl = serverConfig.getUrl();
        }
        if (baseUrl == null || baseUrl.trim().isEmpty())
        {
            baseUrl = "/";
        }
        if (!baseUrl.endsWith("/"))
        {
            baseUrl += "/";
        }
        return baseUrl;
    }

    private String resolvePublicBaseUrl(Map<String, Object> body)
    {
        String configuredBaseUrl = publicAppBaseUrl != null ? publicAppBaseUrl.trim() : "";
        if (isExternalPublicBaseUrl(configuredBaseUrl))
        {
            return configuredBaseUrl;
        }
        if (body != null && body.get("appBaseUrl") != null)
        {
            String appBaseUrl = decodePublicBaseUrl(String.valueOf(body.get("appBaseUrl")).trim());
            if (!appBaseUrl.isEmpty())
            {
                return appBaseUrl;
            }
        }
        return configuredBaseUrl;
    }

    private boolean isExternalPublicBaseUrl(String value)
    {
        if (value == null || value.trim().isEmpty())
        {
            return false;
        }
        String lowerValue = value.trim().toLowerCase();
        if (!lowerValue.startsWith("http://") && !lowerValue.startsWith("https://"))
        {
            return false;
        }
        return !lowerValue.contains("localhost")
                && !lowerValue.contains("127.0.0.1")
                && !lowerValue.contains("0.0.0.0")
                && !lowerValue.contains("[::1]");
    }

    private String decodePublicBaseUrl(String value)
    {
        if (value == null || value.trim().isEmpty())
        {
            return "";
        }
        try
        {
            return URLDecoder.decode(value.trim(), StandardCharsets.UTF_8.name());
        }
        catch (UnsupportedEncodingException e)
        {
            throw new ServiceException("invalid appBaseUrl encoding");
        }
    }

    private Map<String, String> buildPatientEmailVariables(TcmPatient patient, String clinicName)
    {
        String patientEmail = patient != null ? resolvePrimaryEmail(patient) : "";
        Map<String, Object> flattened = patient != null ? PayloadUtils.flatten(patient) : new LinkedHashMap<>();
        Map<String, String> variables = new LinkedHashMap<>();
        variables.put("clinicName", clinicName);
        variables.put("clinicAddress", getSettingValue("clinicAddress"));
        variables.put("clinicPhone", getSettingValue("clinicPhone"));
        variables.put("clinicEmail", getSettingValue("clinicEmail"));
        variables.put("patientId", patient != null ? StringUtils.defaultString(patient.getId()) : "");
        variables.put("patientName", patient != null ? StringUtils.defaultIfBlank(patient.getName(), "Patient") : "Patient");
        variables.put("patientEmail", StringUtils.defaultIfBlank(patientEmail, ""));
        variables.put("patientPhone", StringUtils.defaultIfBlank(patient != null ? patient.getPhone() : "", stringValue(flattened.get("phone"))));
        variables.put("serviceLabel", "");
        variables.put("servicePrice", "");
        variables.put("practitionerName", "");
        variables.put("appointmentDate", "");
        variables.put("appointmentTime", "");
        variables.put("appointmentSummary", "");
        variables.put("previousAppointmentSummary", "");
        variables.put("manageLink", "");
        variables.put("cancelLink", "");
        variables.put("consentLink", "");
        variables.put("intakeLink", "");
        variables.put("consultationId", "");
        variables.put("consultationDate", "");
        variables.put("chiefComplaint", "");
        variables.put("reportLink", "");
        variables.put("invoiceLink", "");
        variables.put("amount", "");
        variables.put("cancellationSource", "");
        return variables;
    }

    private String normalizeClinicName(String value)
    {
        String text = value != null ? value.trim() : "";
        if (StringUtils.isBlank(text)
                || "TCM Clinic".equalsIgnoreCase(text)
                || "TCM Clinic Management System".equalsIgnoreCase(text)
                || "\u8bca\u6240".equals(text))
        {
            return DEFAULT_CLINIC_NAME;
        }
        return text;
    }

    private String stringValue(Object value)
    {
        return value != null ? String.valueOf(value) : "";
    }

    private String resolvePrimaryEmail(TcmPatient patient)
    {
        if (patient == null)
        {
            return "";
        }
        String primary = normalizeEmail(patient.getEmail());
        if (!primary.isEmpty())
        {
            return primary;
        }
        Map<String, Object> flattened = PayloadUtils.flatten(patient);
        Object emails = flattened.get("emails");
        if (emails instanceof List<?>)
        {
            for (Object value : (List<?>) emails)
            {
                String email = normalizeEmail(value);
                if (!email.isEmpty())
                {
                    return email;
                }
            }
        }
        return "";
    }

    private String normalizeEmail(Object value)
    {
        if (value == null)
        {
            return "";
        }
        return String.valueOf(value).trim();
    }

    private String getSettingValue(String key)
    {
        try
        {
            TcmClinicSetting setting = clinicSettingMapper.selectSettingByKey(key);
            return setting != null ? setting.getSettingValue() : "";
        }
        catch (Exception e)
        {
            return "";
        }
    }

}
