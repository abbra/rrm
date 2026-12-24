// UI translations. Strings are looked up by their English text, so an untranslated string simply stays English.
// To add a language: add a catalogue below and its name to LANGS. Sentences with values in them are one entry with
// {name} placeholders: t('{n} selected', { n }). Server error messages are not translated.
const CATALOGS = {
  de: {
    'Source': 'Quelle', 'Bugzilla server URL': 'Bugzilla-Server-URL', 'Bugzilla API key': 'Bugzilla-API-Schlüssel',
    'Bugzilla product': 'Bugzilla-Produkt', 'Test connection & load products': 'Verbindung testen und Produkte laden',
    'Choose a product…': 'Produkt auswählen…', 'Polling and sync': 'Abfrage und Synchronisierung',
    'Bug number:': 'Fehlernummer:', 'Triage bug': 'Fehler einstufen', 'Poll Bugzilla every (minutes)': 'Bugzilla abfragen alle (Minuten)',
    'Workflow': 'Ablauf', 'Manage jobs & deliveries': 'Aufträge und Zustellungen verwalten', 'Back to jobs & events': 'Zurück zu Aufträgen und Ereignissen', 'Manage needinfo': 'Needinfo verwalten', 'Back to needinfo': 'Zurück zu Needinfo', 'Reminders and closure': 'Erinnerungen und Schließen', 'Request settings': 'Anfrageeinstellungen', 'Audit notes': 'Prüfnotizen',
    'Workspace': 'Arbeitsbereich', 'Management': 'Verwaltung', 'Overview': 'Übersicht', 'Needs you': 'Ihre Aufgaben',
    'Mine': 'Meine', 'Failed': 'Fehlgeschlagen', 'All': 'Alle', 'Filters': 'Filter', 'All projects': 'Alle Projekte',
    'Findings': 'Befunde', 'Technical assessment': 'Technische Einschätzung', 'Draft': 'Entwurf', 'History': 'Verlauf', 'View in diff': 'Im Diff zeigen', 'List': 'Liste',
    'Save draft': 'Entwurf speichern', 'Unsaved changes': 'Ungespeicherte Änderungen', 'Search reviews…': 'Prüfungen suchen…',
    'Assigned to you': 'Ihnen zugewiesen', 'Awaiting approval': 'Wartet auf Freigabe', 'Publishing failures': 'Veröffentlichungsfehler',
    'Dashboard': 'Übersicht', 'Review queue': 'Prüfwarteschlange', 'Projects': 'Projekte', 'Jobs & events': 'Aufträge & Ereignisse',
    'Notifications': 'Benachrichtigungen', 'Manage notification channels': 'Benachrichtigungskanäle verwalten', 'Back to notifications': 'Zurück zu Benachrichtigungen', 'Users': 'Benutzer', 'Teams': 'Teams', 'Manage teams': 'Teams verwalten', 'Back to users': 'Zurück zu Benutzern', 'Audit log': 'Protokoll', 'Retention cleanup': 'Aufbewahrung bereinigen', '← Audit log': '← Protokoll',
    'Only administrators can run cleanup.': 'Nur Administratoren können die Bereinigung ausführen.', 'Queued and running': 'In Warteschlange und laufend', 'Approved and publishing': 'Genehmigt und in Veröffentlichung',
    'Decided or published': 'Entschieden oder veröffentlicht', 'Any time': 'Jederzeit', 'Last 7 days': 'Letzte 7 Tage',
    'Discard unsaved project settings?': 'Ungespeicherte Projekteinstellungen verwerfen?', 'Sign out and discard unsaved project settings?': 'Abmelden und ungespeicherte Projekteinstellungen verwerfen?',
    'Delete finished data and audit entries older than their configured retention periods. Project retention overrides apply. This cannot be undone.': 'Abgeschlossene Daten und Protokolleinträge löschen, die älter als ihre eingestellten Aufbewahrungsfristen sind. Abweichende Projekteinstellungen gelten. Dies kann nicht rückgängig gemacht werden.',
    'Logout': 'Abmelden', 'Menu': 'Menü',
    'Skip to content': 'Zum Inhalt springen', 'Loading…': 'Lädt…', 'Colour theme': 'Farbschema',
    'Account': 'Konto', 'Actions': 'Aktionen', 'You do not have permission to manage this project.': 'Sie haben keine Berechtigung, dieses Projekt zu verwalten.', 'No issues synced yet.': 'Noch keine Issues synchronisiert.', 'Project administration': 'Projektverwaltung', '← Project settings': '← Projekteinstellungen', 'Manage projects': 'Projekte verwalten', '← Manage projects': '← Projekte verwalten', 'Add channel': 'Kanal hinzufügen', 'Add user': 'Benutzer hinzufügen',
    'Change your password': 'Passwort ändern', 'How results are treated': 'Umgang mit Ergebnissen', 'Last 30 days': 'Letzte 30 Tage',
    'Recent webhook events': 'Letzte Webhook-Ereignisse', 'Security': 'Sicherheit', 'API tokens': 'API-Token',
    'Candidate duplicates': 'Mögliche Duplikate', 'Contributors': 'Mitwirkende', 'Review': 'Prüfung', 'Triage': 'Triage',
    'Result': 'Ergebnis', 'Error': 'Fehler', 'Log': 'Log', 'Payload': 'Nutzlast', 'Project roles': 'Projektrollen',
    'Signed-in sessions': 'Angemeldete Sitzungen',
    'Webhook events': 'Webhook-Ereignisse', 'Reviews': 'Prüfungen', 'Triage results': 'Triage-Ergebnisse', 'Published': 'Veröffentlicht',
    'Dropped': 'Verworfen', 'Failed jobs': 'Fehlgeschlagene Aufträge', 'Pending in outbox': 'Offen im Ausgang', 'Queued jobs': 'Wartende Aufträge',
    'Failed outbox': 'Fehlgeschlagener Ausgang', 'Published (7 days)': 'Veröffentlicht (7 Tage)', 'No results yet.': 'Noch keine Ergebnisse.',
    'Add labels': 'Labels hinzufügen', 'Apply': 'Anwenden', 'Approve & publish': 'Freigeben & veröffentlichen',
    'Approve selected': 'Auswahl freigeben', 'Cancel': 'Abbrechen', 'Copy': 'Kopieren', 'Copy secret': 'Geheimnis kopieren',
    'Create token': 'Token erstellen', 'Delete': 'Löschen', 'Disable two-factor': 'Zwei-Faktor deaktivieren', 'Drop': 'Verwerfen',
    'Drop selected': 'Auswahl verwerfen', 'Enable': 'Aktivieren', 'Erase a person…': 'Person löschen…', 'Not a duplicate': 'Kein Duplikat',
    'Mark as duplicate': 'Als Duplikat markieren', 'Re-review': 'Erneut prüfen', 'Redeliver': 'Erneut zustellen', 'Refresh': 'Aktualisieren',
    'Regenerate': 'Neu erzeugen', 'Register webhook on forge': 'Webhook im Forge anlegen', 'Remove': 'Entfernen', 'Retry': 'Wiederholen',
    'Revoke': 'Widerrufen', 'Run cleanup now': 'Bereinigung jetzt ausführen', 'Run now': 'Jetzt ausführen', 'Save edits': 'Änderungen speichern', 'Set role': 'Rolle setzen',
    'Set up two-factor': 'Zwei-Faktor einrichten', 'Sign out': 'Abmelden', 'Sign out all other sessions': 'Alle anderen Sitzungen abmelden',
    'Sync issues into memory': 'Issues ins Gedächtnis übernehmen', 'Test connection': 'Verbindung testen', 'Test': 'Test',
    'Export settings': 'Einstellungen exportieren', 'Import settings…': 'Einstellungen importieren…', 'Import project…': 'Projekt importieren…',
    'Compare with the previous review': 'Mit der vorherigen Prüfung vergleichen', 'Reasoning': 'Begründung', 'Dismiss': 'Ausblenden', 'Restore': 'Wiederherstellen',
    'Name': 'Name', 'Slug': 'Kürzel', 'Forge': 'Forge', 'Repository': 'Repository', 'Enabled': 'Aktiv', 'Token': 'Token', 'Pending': 'Offen',
    'Queued': 'Wartend', 'Status': 'Status', 'Created': 'Erstellt', 'Finished': 'Beendet', 'Kind': 'Art', 'Attempts': 'Versuche',
    'Received': 'Empfangen', 'Project': 'Projekt', 'Event': 'Ereignis', 'Outcome': 'Ergebnis', 'Reason': 'Grund', 'Delivery': 'Zustellung',
    'Severity': 'Schwere', 'Pattern': 'Muster', 'Location': 'Ort', 'Message': 'Nachricht', 'Similarity': 'Ähnlichkeit',
    'When': 'Wann', 'Actor': 'Akteur', 'Action': 'Aktion', 'Detail': 'Detail', 'Username': 'Benutzername', 'Role': 'Rolle', 'User': 'Benutzer',
    'Kept': 'Übernommen', 'Edited first': 'Zuerst bearbeitet', 'Results': 'Ergebnisse', 'Auto': 'Automatisch',
    'No findings.': 'Keine Befunde.', 'No candidate duplicates.': 'Keine möglichen Duplikate.', 'Language': 'Sprache',
    'Sign in': 'Anmelden', 'Password': 'Passwort', 'Save': 'Speichern',
  },
  fr: {
    'Source': 'Source', 'Bugzilla server URL': 'URL du serveur Bugzilla', 'Bugzilla API key': 'Clé API Bugzilla',
    'Bugzilla product': 'Produit Bugzilla', 'Test connection & load products': 'Tester la connexion et charger les produits',
    'Choose a product…': 'Choisir un produit…', 'Polling and sync': 'Interrogation et synchronisation',
    'Bug number:': 'Numéro du bogue :', 'Triage bug': 'Trier le bogue', 'Poll Bugzilla every (minutes)': 'Interroger Bugzilla toutes les (minutes)',
    'Workflow': 'Flux de travail', 'Manage jobs & deliveries': 'Gérer les tâches et les livraisons', 'Back to jobs & events': 'Retour aux tâches et événements', 'Manage needinfo': 'Gérer les demandes d’informations', 'Back to needinfo': 'Retour aux demandes d’informations', 'Reminders and closure': 'Rappels et clôture', 'Request settings': 'Paramètres des demandes', 'Audit notes': 'Notes d’audit',
    'Workspace': 'Espace de travail', 'Management': 'Gestion', 'Overview': 'Vue d’ensemble', 'Needs you': 'À traiter',
    'Mine': 'Mes tâches', 'Failed': 'Échecs', 'All': 'Tout', 'Filters': 'Filtres', 'All projects': 'Tous les projets',
    'Findings': 'Constats', 'Technical assessment': 'Évaluation technique', 'Draft': 'Brouillon', 'History': 'Historique', 'View in diff': 'Voir le diff', 'List': 'Liste',
    'Save draft': 'Enregistrer le brouillon', 'Unsaved changes': 'Modifications non enregistrées', 'Search reviews…': 'Rechercher…',
    'Assigned to you': 'Pour vous', 'Awaiting approval': 'En attente de validation', 'Publishing failures': 'Échecs de publication',
    'Dashboard': 'Tableau de bord', 'Review queue': 'File de relecture', 'Projects': 'Projets', 'Jobs & events': 'Tâches et événements',
    'Notifications': 'Notifications', 'Manage notification channels': 'Gérer les canaux de notification', 'Back to notifications': 'Retour aux notifications', 'Users': 'Utilisateurs', 'Teams': 'Équipes', 'Manage teams': 'Gérer les équipes', 'Back to users': 'Retour aux utilisateurs', 'Audit log': 'Journal d\'audit', 'Retention cleanup': 'Nettoyage de la rétention', '← Audit log': '← Journal d’audit',
    'Only administrators can run cleanup.': 'Seuls les administrateurs peuvent lancer le nettoyage.', 'Queued and running': 'En attente et en cours', 'Approved and publishing': 'Approuvés et en cours de publication',
    'Decided or published': 'Décidé ou publié', 'Any time': 'Toute période', 'Last 7 days': '7 derniers jours',
    'Discard unsaved project settings?': 'Abandonner les paramètres du projet non enregistrés ?', 'Sign out and discard unsaved project settings?': 'Se déconnecter et abandonner les paramètres du projet non enregistrés ?',
    'Delete finished data and audit entries older than their configured retention periods. Project retention overrides apply. This cannot be undone.': 'Supprimer les données terminées et les entrées d’audit plus anciennes que leurs durées de rétention configurées. Les réglages propres aux projets s’appliquent. Cette action est irréversible.',
    'Logout': 'Déconnexion',
    'Menu': 'Menu', 'Skip to content': 'Aller au contenu', 'Loading…': 'Chargement…', 'Colour theme': 'Thème de couleurs',
    'Account': 'Compte', 'Actions': 'Actions', 'You do not have permission to manage this project.': 'Vous ne disposez pas des droits nécessaires pour gérer ce projet.', 'No issues synced yet.': 'Aucun ticket synchronisé pour le moment.', 'Project administration': 'Administration du projet', '← Project settings': '← Paramètres du projet', 'Manage projects': 'Gérer les projets', '← Manage projects': '← Gérer les projets', 'Add channel': 'Ajouter un canal', 'Add user': 'Ajouter un utilisateur',
    'Change your password': 'Changer le mot de passe', 'How results are treated': 'Traitement des résultats', 'Last 30 days': '30 derniers jours', 'Recent webhook events': 'Événements webhook récents',
    'Security': 'Sécurité', 'API tokens': 'Jetons d\'API', 'Candidate duplicates': 'Doublons possibles', 'Contributors': 'Contributeurs',
    'Review': 'Relecture', 'Triage': 'Tri', 'Result': 'Résultat', 'Error': 'Erreur',
    'Log': 'Journal', 'Payload': 'Contenu', 'Project roles': 'Rôles du projet', 'Signed-in sessions': 'Sessions ouvertes',
    'Webhook events': 'Événements webhook', 'Reviews': 'Relectures', 'Triage results': 'Résultats du tri', 'Published': 'Publié',
    'Dropped': 'Abandonné', 'Failed jobs': 'Tâches en échec', 'Pending in outbox': 'En attente dans la boîte', 'Queued jobs': 'Tâches en file',
    'Failed outbox': 'Boîte en échec', 'Published (7 days)': 'Publiés (7 jours)', 'No results yet.': 'Aucun résultat.', 'Add labels': 'Ajouter des étiquettes',
    'Apply': 'Appliquer', 'Approve & publish': 'Approuver et publier', 'Approve selected': 'Approuver la sélection', 'Cancel': 'Annuler',
    'Copy': 'Copier', 'Copy secret': 'Copier le secret', 'Create token': 'Créer un jeton', 'Delete': 'Supprimer',
    'Disable two-factor': 'Désactiver la double authentification', 'Drop': 'Abandonner', 'Drop selected': 'Abandonner la sélection', 'Enable': 'Activer',
    'Erase a person…': 'Effacer une personne…', 'Not a duplicate': 'Pas un doublon', 'Mark as duplicate': 'Marquer comme doublon', 'Re-review': 'Relire à nouveau',
    'Redeliver': 'Renvoyer', 'Refresh': 'Actualiser', 'Regenerate': 'Régénérer', 'Register webhook on forge': 'Enregistrer le webhook sur la forge',
    'Remove': 'Retirer', 'Retry': 'Réessayer', 'Revoke': 'Révoquer', 'Run cleanup now': 'Lancer le nettoyage', 'Run now': 'Exécuter maintenant',
    'Save edits': 'Enregistrer les modifications', 'Set role': 'Définir le rôle', 'Set up two-factor': 'Configurer la double authentification', 'Sign out': 'Se déconnecter',
    'Sign out all other sessions': 'Fermer toutes les autres sessions', 'Sync issues into memory': 'Importer les tickets en mémoire', 'Test connection': 'Tester la connexion', 'Test': 'Test',
    'Export settings': 'Exporter les réglages', 'Import settings…': 'Importer des réglages…', 'Import project…': 'Importer un projet…', 'Compare with the previous review': 'Comparer avec la relecture précédente',
    'Reasoning': 'Raisonnement', 'Dismiss': 'Écarter', 'Restore': 'Rétablir', 'Name': 'Nom',
    'Slug': 'Identifiant', 'Forge': 'Forge', 'Repository': 'Dépôt', 'Enabled': 'Actif',
    'Token': 'Jeton', 'Pending': 'En attente', 'Queued': 'En file', 'Status': 'Statut',
    'Created': 'Créé', 'Finished': 'Terminé', 'Kind': 'Type', 'Attempts': 'Tentatives',
    'Received': 'Reçu', 'Project': 'Projet', 'Event': 'Événement', 'Outcome': 'Issue',
    'Reason': 'Raison', 'Delivery': 'Livraison', 'Severity': 'Gravité', 'Pattern': 'Motif',
    'Location': 'Emplacement', 'Message': 'Message', 'Similarity': 'Similarité', 'When': 'Quand',
    'Actor': 'Acteur', 'Action': 'Action', 'Detail': 'Détail', 'Username': 'Nom d\'utilisateur',
    'Role': 'Rôle', 'User': 'Utilisateur', 'Kept': 'Conservés', 'Edited first': 'Modifiés d\'abord',
    'Results': 'Résultats', 'Auto': 'Auto', 'No findings.': 'Aucune remarque.', 'No candidate duplicates.': 'Aucun doublon possible.',
    'Language': 'Langue', 'Sign in': 'Se connecter', 'Password': 'Mot de passe', 'Save': 'Enregistrer',
  },
  es: {
    'Source': 'Origen', 'Bugzilla server URL': 'URL del servidor Bugzilla', 'Bugzilla API key': 'Clave de API de Bugzilla',
    'Bugzilla product': 'Producto de Bugzilla', 'Test connection & load products': 'Probar conexión y cargar productos',
    'Choose a product…': 'Elegir un producto…', 'Polling and sync': 'Consulta y sincronización',
    'Bug number:': 'Número de error:', 'Triage bug': 'Clasificar error', 'Poll Bugzilla every (minutes)': 'Consultar Bugzilla cada (minutos)',
    'Workflow': 'Flujo de trabajo', 'Manage jobs & deliveries': 'Administrar tareas y entregas', 'Back to jobs & events': 'Volver a tareas y eventos', 'Manage needinfo': 'Administrar solicitudes de información', 'Back to needinfo': 'Volver a solicitudes de información', 'Reminders and closure': 'Recordatorios y cierre', 'Request settings': 'Ajustes de solicitudes', 'Audit notes': 'Notas de auditoría',
    'Workspace': 'Espacio de trabajo', 'Management': 'Gestión', 'Overview': 'Resumen', 'Needs you': 'Requiere atención',
    'Mine': 'Mías', 'Failed': 'Fallidas', 'All': 'Todas', 'Filters': 'Filtros', 'All projects': 'Todos los proyectos',
    'Findings': 'Hallazgos', 'Technical assessment': 'Evaluación técnica', 'Draft': 'Borrador', 'History': 'Historial', 'View in diff': 'Ver en el diff', 'List': 'Lista',
    'Save draft': 'Guardar borrador', 'Unsaved changes': 'Cambios sin guardar', 'Search reviews…': 'Buscar revisiones…',
    'Assigned to you': 'Asignadas a ti', 'Awaiting approval': 'Pendientes de aprobación', 'Publishing failures': 'Errores de publicación',
    'Dashboard': 'Panel', 'Review queue': 'Cola de revisión', 'Projects': 'Proyectos', 'Jobs & events': 'Tareas y eventos',
    'Notifications': 'Notificaciones', 'Manage notification channels': 'Administrar canales de notificación', 'Back to notifications': 'Volver a notificaciones', 'Users': 'Usuarios', 'Teams': 'Equipos', 'Manage teams': 'Administrar equipos', 'Back to users': 'Volver a usuarios', 'Audit log': 'Registro de auditoría', 'Retention cleanup': 'Limpieza de retención', '← Audit log': '← Registro de auditoría',
    'Only administrators can run cleanup.': 'Solo los administradores pueden ejecutar la limpieza.', 'Queued and running': 'En cola y en curso', 'Approved and publishing': 'Aprobados y publicándose',
    'Decided or published': 'Decidido o publicado', 'Any time': 'Cualquier momento', 'Last 7 days': 'Últimos 7 días',
    'Discard unsaved project settings?': '¿Descartar los ajustes del proyecto sin guardar?', 'Sign out and discard unsaved project settings?': '¿Cerrar sesión y descartar los ajustes del proyecto sin guardar?',
    'Delete finished data and audit entries older than their configured retention periods. Project retention overrides apply. This cannot be undone.': 'Eliminar datos finalizados y entradas de auditoría anteriores a sus períodos de retención configurados. Se aplican las excepciones de cada proyecto. Esta acción no se puede deshacer.',
    'Logout': 'Salir',
    'Menu': 'Menú', 'Skip to content': 'Saltar al contenido', 'Loading…': 'Cargando…', 'Colour theme': 'Tema de color',
    'Account': 'Cuenta', 'Actions': 'Acciones', 'You do not have permission to manage this project.': 'No tienes permiso para administrar este proyecto.', 'No issues synced yet.': 'Aún no hay incidencias sincronizadas.', 'Project administration': 'Administración del proyecto', '← Project settings': '← Ajustes del proyecto', 'Manage projects': 'Administrar proyectos', '← Manage projects': '← Administrar proyectos', 'Add channel': 'Añadir canal', 'Add user': 'Añadir usuario',
    'Change your password': 'Cambiar la contraseña', 'How results are treated': 'Tratamiento de los resultados', 'Last 30 days': 'Últimos 30 días', 'Recent webhook events': 'Eventos de webhook recientes',
    'Security': 'Seguridad', 'API tokens': 'Tokens de API', 'Candidate duplicates': 'Posibles duplicados', 'Contributors': 'Colaboradores',
    'Review': 'Revisión', 'Triage': 'Triaje', 'Result': 'Resultado', 'Error': 'Error',
    'Log': 'Registro', 'Payload': 'Carga útil', 'Project roles': 'Roles del proyecto', 'Signed-in sessions': 'Sesiones iniciadas',
    'Webhook events': 'Eventos de webhook', 'Reviews': 'Revisiones', 'Triage results': 'Resultados del triaje', 'Published': 'Publicado',
    'Dropped': 'Descartado', 'Failed jobs': 'Tareas fallidas', 'Pending in outbox': 'Pendientes en la bandeja', 'Queued jobs': 'Tareas en cola',
    'Failed outbox': 'Bandeja fallida', 'Published (7 days)': 'Publicados (7 días)', 'No results yet.': 'Aún no hay resultados.', 'Add labels': 'Añadir etiquetas',
    'Apply': 'Aplicar', 'Approve & publish': 'Aprobar y publicar', 'Approve selected': 'Aprobar selección', 'Cancel': 'Cancelar',
    'Copy': 'Copiar', 'Copy secret': 'Copiar el secreto', 'Create token': 'Crear token', 'Delete': 'Eliminar',
    'Disable two-factor': 'Desactivar doble factor', 'Drop': 'Descartar', 'Drop selected': 'Descartar selección', 'Enable': 'Activar',
    'Erase a person…': 'Borrar a una persona…', 'Not a duplicate': 'No es duplicado', 'Mark as duplicate': 'Marcar como duplicado', 'Re-review': 'Revisar de nuevo',
    'Redeliver': 'Reenviar', 'Refresh': 'Actualizar', 'Regenerate': 'Regenerar', 'Register webhook on forge': 'Registrar webhook en la forja',
    'Remove': 'Quitar', 'Retry': 'Reintentar', 'Revoke': 'Revocar', 'Run cleanup now': 'Ejecutar limpieza ahora', 'Run now': 'Ejecutar ahora',
    'Save edits': 'Guardar cambios', 'Set role': 'Asignar rol', 'Set up two-factor': 'Configurar doble factor', 'Sign out': 'Cerrar sesión',
    'Sign out all other sessions': 'Cerrar todas las demás sesiones', 'Sync issues into memory': 'Sincronizar incidencias en memoria', 'Test connection': 'Probar conexión', 'Test': 'Probar',
    'Export settings': 'Exportar ajustes', 'Import settings…': 'Importar ajustes…', 'Import project…': 'Importar proyecto…', 'Compare with the previous review': 'Comparar con la revisión anterior',
    'Reasoning': 'Razonamiento', 'Dismiss': 'Descartar', 'Restore': 'Restaurar', 'Name': 'Nombre',
    'Slug': 'Identificador', 'Forge': 'Forja', 'Repository': 'Repositorio', 'Enabled': 'Activo',
    'Token': 'Token', 'Pending': 'Pendiente', 'Queued': 'En cola', 'Status': 'Estado',
    'Created': 'Creado', 'Finished': 'Finalizado', 'Kind': 'Tipo', 'Attempts': 'Intentos',
    'Received': 'Recibido', 'Project': 'Proyecto', 'Event': 'Evento', 'Outcome': 'Resultado',
    'Reason': 'Motivo', 'Delivery': 'Entrega', 'Severity': 'Gravedad', 'Pattern': 'Patrón',
    'Location': 'Ubicación', 'Message': 'Mensaje', 'Similarity': 'Similitud', 'When': 'Cuándo',
    'Actor': 'Actor', 'Action': 'Acción', 'Detail': 'Detalle', 'Username': 'Usuario',
    'Role': 'Rol', 'User': 'Usuario', 'Kept': 'Conservados', 'Edited first': 'Editados antes',
    'Results': 'Resultados', 'Auto': 'Auto', 'No findings.': 'Sin hallazgos.', 'No candidate duplicates.': 'Sin posibles duplicados.',
    'Language': 'Idioma', 'Sign in': 'Iniciar sesión', 'Password': 'Contraseña', 'Save': 'Guardar',
  },
};

export const LANGS = { en: 'English', de: 'Deutsch', fr: 'Français', es: 'Español' };

export function currentLang() {
  const saved = localStorage.getItem('rrm-lang');
  if (saved && saved in LANGS) return saved;
  const guess = (navigator.language || 'en').slice(0, 2);
  return guess in LANGS ? guess : 'en';
}

const catalog = CATALOGS[currentLang()] || {};
// vars fills the {name} placeholders, so a sentence with values in it is one catalogue entry.
export function t(s, vars) {
  const text = typeof s === 'string' && Object.hasOwn(catalog, s) ? catalog[s] : s;
  return vars ? text.replace(/\{(\w+)\}/g, (m, k) => (Object.hasOwn(vars, k) ? vars[k] : m)) : text;
}

// Sentences the server (workflow.py) sends with the values already filled in.
const SERVER_TEXT = ['{n} of {need} approvals', '{n} different approvers needed', 'closing an issue needs {n} approvers',
  'escalated to {who} after {n} h', 'assigned to {who}', 'SLA {n} h',
  'Needs at least {n} reviewed triage results, with both duplicates and non-duplicates.'].map((key) => [key, new RegExp(`^${key.replace(/\{(\w+)\}/g, '(?<$1>.+)')}$`)]);
export function tServer(s) {
  if (Object.hasOwn(catalog, s)) return catalog[s];
  for (const [key, re] of SERVER_TEXT) {
    const m = re.exec(s);
    if (m) return t(key, m.groups);
  }
  return s;
}
export function setLang(lang) {
  localStorage.setItem('rrm-lang', lang);
  location.reload();
}

// Static markup in index.html: translate text and aria-labels once at load.
export function translatePage(root = document) {
  document.documentElement.lang = currentLang();
  for (const el of root.querySelectorAll('[data-t], a, #nav a span, button, #main > p, .skip')) {
    if (el.children.length === 0 && el.textContent.trim()) el.textContent = t(el.textContent.trim());
  }
  for (const el of root.querySelectorAll('[aria-label]')) el.setAttribute('aria-label', t(el.getAttribute('aria-label')));
}
