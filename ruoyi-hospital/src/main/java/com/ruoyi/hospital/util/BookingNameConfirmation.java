package com.ruoyi.hospital.util;

import java.util.Arrays;
import java.util.Locale;
import java.util.regex.Pattern;
import org.apache.commons.codec.digest.DigestUtils;
import com.alibaba.fastjson2.JSON;
import com.ruoyi.hospital.domain.TcmPatient;

/** An admin merge can confirm a reversed pair of structured names for one current email. */
public final class BookingNameConfirmation
{
    public static final String KEY = "confirmedBookingNameOrderV1";
    private static final Pattern WHITESPACE = Pattern.compile("[\\p{Z}\\s]+");

    private BookingNameConfirmation() {}

    public static String normalizedName(String value)
    {
        return value == null ? "" : WHITESPACE.matcher(value).replaceAll(" ").trim().toLowerCase(Locale.ROOT);
    }

    public static boolean reversed(TcmPatient patient, String firstName, String lastName, String email)
    {
        if (email == null || email.trim().isEmpty() || patient.getEmail() == null
                || !email.trim().equalsIgnoreCase(patient.getEmail().trim())) return false;
        String first = normalizedName(firstName);
        String last = normalizedName(lastName);
        return !first.isEmpty() && !last.isEmpty() && !first.equals(last)
                && first.equals(normalizedName(patient.getLastName())) && last.equals(normalizedName(patient.getFirstName()));
    }

    public static String fingerprint(TcmPatient patient)
    {
        // Bind the clinic's decision to this record's exact identity, including its current email.
        return DigestUtils.sha256Hex(JSON.toJSONString(Arrays.asList(patient.getId(),
                normalizedName(patient.getFirstName()), normalizedName(patient.getLastName()),
                patient.getEmail().trim().toLowerCase(Locale.ROOT))));
    }
}
