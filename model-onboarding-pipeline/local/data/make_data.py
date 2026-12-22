#!/usr/bin/env python3
"""
Builds the S3 inputs the workflow expects (uploaded by setup.sh to argo-artifacts):

  traffic-profiles/rag/prompts.jsonl  vllm bench custom dataset ({"prompt", "output_tokens"})
  traffic-profiles/rag/trace.json     GuideLLM data file, SAME samples ({"prompt", "output_tokens_count"})
  eval-sets/domain/v1.jsonl           synthetic domain set (question, context, reference, rubric, category, id)

The "rag" profile is approximated from ShareGPT: a long first user turn used as
context + question, output capped short. Not real production traffic.
"""
import json
import random
import sys
from pathlib import Path

SHAREGPT = Path.home() / "workspace/vllm-bench/ShareGPT_V3_unfiltered_cleaned_split.json"
OUT = Path(__file__).resolve().parent / "out"
N = 500

DOMAIN = [
    # (category, question, context, reference)
    ("payments", "Quel est le délai maximal d'exécution d'un virement SEPA standard ?",
     "Règlement SEPA : un virement SEPA standard doit être crédité au plus tard à la fin du jour ouvrable suivant la réception de l'ordre.",
     "Au plus tard à la fin du jour ouvrable suivant la réception de l'ordre (J+1 ouvré)."),
    ("payments", "Un virement SEPA instantané est-il disponible 24h/24 ?",
     "Le virement SEPA instantané (SCT Inst) est disponible 24h/24, 7j/7, 365 jours par an, avec des fonds disponibles en moins de 10 secondes.",
     "Oui, 24h/24 et 7j/7, avec des fonds disponibles en moins de 10 secondes."),
    ("payments", "Quel identifiant faut-il pour émettre un virement SEPA ?",
     "Pour émettre un virement SEPA, le donneur d'ordre doit fournir l'IBAN du bénéficiaire. Le BIC n'est plus obligatoire pour les virements dans l'espace SEPA.",
     "L'IBAN du bénéficiaire ; le BIC n'est plus obligatoire."),
    ("payments", "Combien de temps un client a-t-il pour contester un prélèvement SEPA autorisé ?",
     "Pour un prélèvement SEPA autorisé, le débiteur peut demander le remboursement dans un délai de 8 semaines à compter du débit, sans avoir à se justifier.",
     "8 semaines à compter du débit, sans justification."),
    ("payments", "Et pour un prélèvement non autorisé ?",
     "En cas de prélèvement SEPA non autorisé (absence de mandat), le délai de contestation est de 13 mois à compter du débit.",
     "13 mois à compter du débit."),
    ("cards", "Que doit faire un client qui perd sa carte bancaire ?",
     "En cas de perte ou de vol de la carte, le titulaire doit faire opposition sans tarder auprès de sa banque ou du centre d'opposition, puis confirmer par écrit si demandé.",
     "Faire opposition immédiatement auprès de la banque ou du centre d'opposition."),
    ("cards", "Quelle est la franchise maximale en cas d'utilisation frauduleuse avec code avant opposition ?",
     "Avant opposition, en cas de perte ou de vol avec utilisation du code confidentiel, la franchise à la charge du titulaire est plafonnée à 50 euros.",
     "50 euros."),
    ("cards", "Le titulaire supporte-t-il les opérations frauduleuses après opposition ?",
     "Après l'opposition, les opérations frauduleuses ne sont pas à la charge du titulaire, sauf agissement frauduleux de sa part.",
     "Non, sauf agissement frauduleux de sa part."),
    ("cards", "Qu'est-ce que l'authentification forte (DSP2) ?",
     "La DSP2 impose l'authentification forte : au moins deux éléments parmi connaissance (code), possession (téléphone) et inhérence (biométrie).",
     "Au moins deux facteurs parmi connaissance, possession et inhérence."),
    ("cards", "Le paiement sans contact a-t-il un plafond par opération ?",
     "En France, le paiement sans contact est plafonné à 50 euros par opération ; au-delà, la saisie du code est requise.",
     "Oui, 50 euros par opération ; au-delà le code est demandé."),
    ("accounts", "Qu'est-ce que le droit au compte ?",
     "Toute personne domiciliée en France dépourvue de compte et qui s'est vu refuser l'ouverture peut saisir la Banque de France, qui désigne un établissement tenu d'ouvrir un compte.",
     "Une personne sans compte, après un refus, peut saisir la Banque de France qui désigne une banque obligée d'ouvrir un compte."),
    ("accounts", "Combien de temps une banque a-t-elle pour clôturer un compte à la demande du client ?",
     "La clôture d'un compte de dépôt à l'initiative du client est gratuite et doit intervenir dans les meilleurs délais ; la banque ne peut exiger de préavis supérieur à 30 jours.",
     "Gratuitement, dans les meilleurs délais, avec un préavis maximal de 30 jours."),
    ("accounts", "La mobilité bancaire est-elle payante ?",
     "Le service d'aide à la mobilité bancaire est gratuit : la nouvelle banque se charge de transférer les prélèvements et virements récurrents.",
     "Non, il est gratuit ; la nouvelle banque transfère les opérations récurrentes."),
    ("accounts", "Quel est le plafond du Livret A pour un particulier ?",
     "Le plafond de dépôt du Livret A est de 22 950 euros pour une personne physique, hors intérêts capitalisés.",
     "22 950 euros, hors intérêts capitalisés."),
    ("accounts", "Peut-on détenir plusieurs Livrets A ?",
     "Une personne ne peut détenir qu'un seul Livret A, toutes banques confondues.",
     "Non, un seul Livret A par personne."),
    ("credit", "Quel est le délai de rétractation d'un crédit à la consommation ?",
     "L'emprunteur dispose d'un délai de rétractation de 14 jours calendaires à compter de l'acceptation de l'offre de crédit à la consommation.",
     "14 jours calendaires à compter de l'acceptation de l'offre."),
    ("credit", "Quel est le délai de réflexion pour une offre de prêt immobilier ?",
     "Pour un prêt immobilier, l'emprunteur ne peut accepter l'offre qu'après un délai de réflexion de 10 jours suivant sa réception.",
     "10 jours après réception de l'offre."),
    ("credit", "Que signifie le TAEG ?",
     "Le TAEG (taux annuel effectif global) inclut le taux nominal et tous les frais obligatoires : frais de dossier, assurance exigée, garanties.",
     "Le taux annuel effectif global, qui inclut taux nominal et frais obligatoires (dossier, assurance exigée, garanties)."),
    ("credit", "Un emprunteur peut-il changer d'assurance de prêt immobilier ?",
     "Depuis la loi Lemoine, l'emprunteur peut résilier et changer d'assurance de prêt immobilier à tout moment, à garanties équivalentes.",
     "Oui, à tout moment depuis la loi Lemoine, à garanties équivalentes."),
    ("credit", "Quel est le taux d'endettement maximal recommandé par le HCSF ?",
     "Le Haut Conseil de stabilité financière recommande un taux d'effort maximal de 35 % des revenus, assurance comprise.",
     "35 % des revenus, assurance comprise."),
]


def traffic():
    data = json.load(open(SHAREGPT))
    rng = random.Random(42)
    rng.shuffle(data)
    rows = []
    for conv in data:
        turns = conv.get("conversations", [])
        if len(turns) < 2 or turns[0]["from"] != "human" or turns[1]["from"] != "gpt":
            continue
        prompt, answer = turns[0]["value"].strip(), turns[1]["value"].strip()
        # rag-like: long input, short output
        if not (1500 <= len(prompt) <= 12000):
            continue
        out_tokens = max(16, min(256, int(len(answer.split()) * 1.3)))
        rows.append((prompt, out_tokens))
        if len(rows) == N:
            break
    if len(rows) < N:
        sys.exit(f"only {len(rows)} usable samples")
    return rows


def main():
    base = OUT / "traffic-profiles" / "rag"
    base.mkdir(parents=True, exist_ok=True)
    rows = traffic()
    with open(base / "prompts.jsonl", "w") as f:
        for p, o in rows:
            f.write(json.dumps({"prompt": p, "output_tokens": o}, ensure_ascii=False) + "\n")
    json.dump([{"prompt": p, "output_tokens_count": o} for p, o in rows],
              open(base / "trace.json", "w"), ensure_ascii=False)

    dom = OUT / "eval-sets" / "domain"
    dom.mkdir(parents=True, exist_ok=True)
    with open(dom / "v1.jsonl", "w") as f:
        for i, (cat, q, ctx, ref) in enumerate(DOMAIN):
            f.write(json.dumps({
                "id": f"d{i:03d}", "category": cat, "question": q, "context": ctx,
                "reference": ref, "rubric": "exactitude, complétude, fidélité au contexte",
            }, ensure_ascii=False) + "\n")
    print(f"{len(rows)} traffic samples, {len(DOMAIN)} domain items -> {OUT}")


if __name__ == "__main__":
    main()
