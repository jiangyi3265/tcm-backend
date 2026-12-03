package com.ruoyi.hospital.controller;

import com.github.pagehelper.PageHelper;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.function.Function;
import java.util.function.Supplier;

/** Limits the database read before applying the same visibility checks as the full list. */
final class ClinicalListFirstPage
{
    private static final int PAGE_SIZE = 20;

    private ClinicalListFirstPage() {}

    static <T> Map<String, Object> read(Supplier<List<T>> fetch, Function<List<T>, List<Map<String, Object>>> visible)
    {
        List<Map<String, Object>> rows = new ArrayList<>();
        int offset = 0;
        int batchSize = PAGE_SIZE + 1;
        while (true)
        {
            List<T> batch;
            try
            {
                PageHelper.offsetPage(offset, batchSize, false);
                batch = fetch.get();
            }
            finally
            {
                PageHelper.clearPage();
            }
            if (!batch.isEmpty()) rows.addAll(visible.apply(batch));
            boolean exhausted = batch.size() < batchSize;
            if (rows.size() >= PAGE_SIZE || exhausted)
            {
                int end = Math.min(PAGE_SIZE, rows.size());
                Map<String, Object> page = new java.util.HashMap<>();
                page.put("rows", rows.subList(0, end));
                page.put("complete", exhausted && rows.size() == end);
                return page;
            }
            offset += batch.size();
            batchSize = 100;
        }
    }
}
