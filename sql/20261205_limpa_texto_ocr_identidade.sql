-- DocWallet: apaga o texto bruto do OCR que já foi guardado de documentos de identidade
-- (RG, CNH, passaporte) e de saúde. Os campos úteis (tipo, número, validade, emissor,
-- resumo) continuam. Rodar uma vez no Postgres da DocWallet, depois do deploy.
update document_intelligence
   set raw_text = null
 where document_type in ('IDENTITY', 'MEDICAL_DOCUMENT')
   and raw_text is not null;
