CREATE TABLE analytics.traffic AS
SELECT
    s.device,
    COUNT(*) AS sessions,
    SUM(s.pages) AS pages
FROM raw.web_sessions AS s
WHERE s.device IN ('mobile', 'desktop')
GROUP BY s.device;
