CREATE VIEW visible_team_materials AS
SELECT DISTINCT ON (document_key) id, filename, onboarding
FROM (
    SELECT id, filename, onboarding,
           CASE
               WHEN lower(normalize(filename)) ~ '^работа с партн[её]рами цип( [(][0-9]+[)])?[.]docx$'
                   THEN 'cip-partners-docx'
               ELSE encode(sha256(content), 'hex')
           END AS document_key
    FROM team_materials
) AS documents
ORDER BY document_key, onboarding DESC, id DESC;
