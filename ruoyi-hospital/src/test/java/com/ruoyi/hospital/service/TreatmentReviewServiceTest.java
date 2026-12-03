package com.ruoyi.hospital.service;

import static org.junit.jupiter.api.Assertions.*;
import java.util.Arrays;
import java.util.Date;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import com.alibaba.fastjson2.JSONObject;
import com.ruoyi.common.exception.ServiceException;
import com.ruoyi.hospital.domain.TcmConsultation;

class TreatmentReviewServiceTest
{
    private TcmConsultation visit(String id, String patient, String date, long created)
    {
        TcmConsultation v = new TcmConsultation();
        v.setId(id);
        v.setPatientId(patient);
        v.setConsultDate(date);
        v.setCreateTime(new Date(created));
        JSONObject payload = new JSONObject();
        payload.put("prognosis", "prognosis-" + id);
        payload.put("feedback", "legacy-" + id);
        payload.put("previousPrognosisReview", "review-of-prior-at-" + id);
        v.setPayload(payload.toJSONString());
        return v;
    }

    @Test
    void returnsImmediatePriorPrognosisAndImmediateFollowingReviewWithoutChangingAnyChart()
    {
        TcmConsultation first = visit("a", "p", "2026-11-01", 100);
        first.setStatus("paid");
        TcmConsultation second = visit("b", "p", "2026-11-02", 300);
        TcmConsultation third = visit("c", "p", "2026-11-02 10:00:00", 400);
        TcmConsultation other = visit("other", "q", "2026-11-02", 350);
        TcmConsultation deleted = visit("deleted", "p", "2026-11-02", 360);
        deleted.setDeletedAt("2026-11-05");
        List<TcmConsultation> records = Arrays.asList(other, third, deleted, first, second);

        assertEquals("review-of-prior-at-b", TreatmentReviewService.resolve(records, "p", "a", first.getConsultDate(),
                v -> true).get("currentFeedback"));
        Map<String, String> middle = TreatmentReviewService.resolve(records, "p", "b", second.getConsultDate(), v -> true);
        assertEquals("prognosis-a", middle.get("previousPrognosis"));
        assertEquals("review-of-prior-at-c", middle.get("currentFeedback"));
        Map<String, String> last = TreatmentReviewService.resolve(records, "p", "c", third.getConsultDate(), v -> true);
        assertEquals("prognosis-b", last.get("previousPrognosis"));
        assertFalse(last.containsKey("currentFeedback"));
        assertEquals("legacy-a", JSONObject.parseObject(first.getPayload()).getString("feedback"));
        assertThrows(ServiceException.class,
                () -> TreatmentReviewService.resolve(records, "p", "other", other.getConsultDate(), v -> true));
    }

    @Test
    void handlesNewAndBackdatedVisitsBlanksAndRestrictedNeighbours()
    {
        TcmConsultation first = visit("a", "p", "2026-11-01", 300);
        TcmConsultation second = visit("b", "p", "2026-11-02", 100);
        TcmConsultation third = visit("c", "p", "2026-11-04", 200);
        List<TcmConsultation> records = Arrays.asList(third, first, second);
        assertEquals("prognosis-b", TreatmentReviewService.resolve(records, "p", null, "2026-11-02",
                v -> true).get("previousPrognosis"));
        assertTrue(TreatmentReviewService.resolve(records, "p", null, "2026-10-01", v -> true).isEmpty());
        assertFalse(TreatmentReviewService.resolve(records, "p", "c", "2026-11-04", v -> v != second)
                .containsKey("previousPrognosis"));
        assertFalse(TreatmentReviewService.resolve(records, "p", "a", "2026-11-01", v -> v != second)
                .containsKey("currentFeedback"));
        assertThrows(ServiceException.class, () -> TreatmentReviewService.resolve(records, "p", "b", "2026-11-02", v -> v != second));
        second.setPayload("{}");
        assertEquals("", TreatmentReviewService.resolve(records, "p", "a", first.getConsultDate(), v -> true).get("currentFeedback"));
        assertEquals("", TreatmentReviewService.resolve(records, "p", "c", third.getConsultDate(), v -> true).get("previousPrognosis"));
    }
}
