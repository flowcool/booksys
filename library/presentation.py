"""Pure allowlisted presentation fields; no storage or service dependency."""
from __future__ import annotations
from typing import Any

def bounded(value: Any, length: int = 240) -> str:
    return str(value or '')[:length]


def operator_reason(value: Any) -> str:
    reason = bounded(value)
    messages = {
        'Transfer is not confirmed finished': 'Téléchargement non terminé : le fichier sera examiné après sa fin.',
        'Skipped mirror link': 'Miroir ignoré par pyLoad. Ce lien ne fournit aucun fichier validé.',
        'Offline mirror link': 'Miroir hors ligne. Ce lien ne fournit aucun fichier validé.',
        'Failed mirror link': 'Miroir en échec. Consulter pyLoad.',
        'Downloader reports an error; inspect pyLoad': 'Le téléchargement signale une erreur. Consulter pyLoad.',
        'Printed ISBN is missing, invalid or contradictory in the bounded window': 'ISBN absent, invalide ou contradictoire dans les pages examinées.',
        'Non-ISBN identity requires two independent upstream sources': 'Sans ISBN, deux sources indépendantes doivent confirmer cette édition.',
        'Multipart representation': 'Fichier en plusieurs parties : assemblage non pris en charge.',
        'Multiple image groups: possible multi-work archive': 'Plusieurs groupes d’images : cette archive peut contenir plusieurs ouvrages.',
        'Unsupported or ambiguous suffix': 'Extension de fichier non prise en charge ou ambiguë.',
        'LibraryError: Nested container or unauthorized archive content': 'Archive imbriquée ou contenu non autorisé.',
        'LibraryError: Active PDF content or attachment': 'PDF avec contenu actif ou pièce jointe : traitement refusé.',
        'Metadata not attempted': 'Métadonnées à examiner lors d’un prochain cycle.',
        'Private chapter': 'Chapitre conservé en privé.',
        'Private extract': 'Extrait conservé en privé.',
    }
    return messages.get(reason, reason)


def terminal_transfer(status: Any) -> tuple[str, str] | None:
    """Pinned pyLoad terminal states affect presentation, never file admission."""
    if type(status) is not int:
        return None
    return {4: ('stopped', 'Skipped mirror link'), 1: ('blocked', 'Offline mirror link'),
            8: ('blocked', 'Failed mirror link')}.get(status)


def reader_publication(asset: dict[str, Any]) -> tuple[str, str]:
    if asset.get('work_result', {}).get('status') == 'private':
        return 'Privé', ''
    admission = asset.get('admission', {})
    selection = asset.get('reader_selection', {})
    publication = {'periodical': 'Périodiques', 'classified': 'classified', 'webtoon': 'webtoon',
                   'holding': 'À identifier'}.get(admission.get('status'), 'pending')
    if selection.get('duplicate_of'):
        return 'duplicate', 'Pages identiques. Copie de référence : ' + selection['duplicate_of']
    if selection.get('retained_for'):
        return 'retained', 'Autre scan conservé. Copie publiée : ' + selection['retained_for']
    review = {'work_unconfirmed': 'Identité commune à confirmer.',
              'distinct_edition': 'Édition à conserver séparément.',
              'pages_unavailable': 'Comparaison des pages indisponible.',
              'pages_differ': 'Pages différentes.',
              'copy_unverified': 'Copie existante à vérifier.'}.get(selection.get('review'), '')
    return publication, 'À vérifier : ' + review if review else ''
