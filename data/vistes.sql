-- Vistes senzilles per al model (una fila per barri o per districte)
-- SEXE (padró BCN): 1 = dones, 2 = homes (comprovat amb Idescat f318/f320 per a Barcelona)

-- Les unions es fan pel CODI (no pel nom): el fitxer de renda escriu "Sarrià-St. Gervasi"
-- i el del padró "Sarrià-Sant Gervasi". Els noms surten sempre del padró.
CREATE OR REPLACE VIEW poblacio_barris AS
SELECT TRY_CAST(Codi_Districte AS INTEGER) AS codi_districte,
       TRY_CAST(Codi_Barri AS INTEGER)     AS codi_barri,
       MAX(Nom_Districte) AS districte,
       MAX(Nom_Barri)     AS barri,
       SUM(Valor)                                   AS habitants,
       SUM(CASE WHEN SEXE = 2 THEN Valor ELSE 0 END) AS homes,
       SUM(CASE WHEN SEXE = 1 THEN Valor ELSE 0 END) AS dones
FROM poblacio_sexe_2026
GROUP BY 1, 2;

CREATE OR REPLACE VIEW poblacio_districtes AS
SELECT TRY_CAST(Codi_Districte AS INTEGER) AS codi_districte,
       MAX(Nom_Districte) AS districte,
       SUM(Valor)                                   AS habitants,
       SUM(CASE WHEN SEXE = 2 THEN Valor ELSE 0 END) AS homes,
       SUM(CASE WHEN SEXE = 1 THEN Valor ELSE 0 END) AS dones
FROM poblacio_sexe_2026
GROUP BY 1;

CREATE OR REPLACE VIEW renda_barris AS
SELECT TRY_CAST(Codi_Barri AS INTEGER) AS codi_barri,
       CAST(ROUND(AVG(Import_Euros)) AS INTEGER) AS renda_euros_persona
FROM renda_persona_2023
GROUP BY 1;

CREATE OR REPLACE VIEW renda_districtes AS
SELECT TRY_CAST(Codi_Districte AS INTEGER) AS codi_districte,
       CAST(ROUND(AVG(Import_Euros)) AS INTEGER) AS renda_euros_persona
FROM renda_persona_2023
GROUP BY 1;

CREATE OR REPLACE VIEW barris_resum AS
SELECT p.districte, p.barri, p.habitants, p.homes, p.dones, r.renda_euros_persona
FROM poblacio_barris p
LEFT JOIN renda_barris r ON p.codi_barri = r.codi_barri;

-- Idescat, El municipi en xifres (EMEX): totes les dades oficials en format llarg
CREATE OR REPLACE VIEW emex AS
SELECT territori,
       CASE tipus_territori WHEN 'mun' THEN 'municipi' WHEN 'com' THEN 'comarca' ELSE 'catalunya' END AS tipus,
       indicador_id,
       indicador,
       tema,
       unitat,
       "any" AS any_dada,
       TRY_CAST(valor AS DOUBLE) AS valor
FROM emex_dades;
