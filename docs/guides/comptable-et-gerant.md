# Guide de la comptable et du gérant – LYAM

Pour la comptable et le gérant de Bruge Voyages. Montants en MRU. Dans l'application, le gérant
apparaît comme « Responsable ».

Sur téléphone, le menu du bas est court. Pour le travail du soir et du matin (écarts, validations,
journées), un ordinateur ou une tablette est plus confortable : tout le menu (« Écarts »,
« À valider », « Journées », « Partenaires », « Équipe ») est sur le côté.

**Nouvel aspect (décembre 2026).** L'application s'appelle désormais **LYAM** et passe en thème
sombre. Rien ne change dans ce que vous faites : les mêmes pages, aux mêmes adresses, avec les mêmes
boutons. Le menu reste à gauche (à droite en arabe) ; en haut de chaque page, une ligne rappelle où
vous êtes (« LYAM › votre agence › la page »). Le tableau de bord commence par des raccourcis
(« Discussion », « Bilan des ventes », « Écarts », « Journées »). Les factures, avoirs, relances et
situations à imprimer restent **blancs, en noir sur blanc**, à l'écran comme sur papier.

## 1. Envoyer le rapport Amadeus (TJQ)

1. Exportez le rapport TJQ du jour depuis Amadeus en fichier Excel (.xlsx, 10 Mo au plus).
2. Dans l'application : « Envoyer un rapport », choisissez le fichier, « Envoyer ».
3. La page « Rapport envoyé » montre les billets lus et la **comparaison avec les ventes**.
   Touchez « Voir les écarts de ce jour ».

Renvoyer le rapport du même jour refait la comparaison ; les décisions déjà prises restent si la
ligne n'a pas changé. Un rapport pour une journée clôturée est refusé.

## 2. Lire la comparaison et les écarts

Menu « Écarts », choisissez le « Jour », « Afficher ». En haut : billets identiques, écarts
bloquants, billets annulés, billets déplacés.

| Type | Sens |
|---|---|
| **Différent** | un champ (coût, nom, compagnie, réservation…) diffère entre la vente et Amadeus |
| **Non envoyé** | billet dans Amadeus, saisi par personne : « Saisir cette vente » (pour un jour passé, vous seuls pouvez le faire), ou « Pas une vente » avec un motif si ce billet ne sera jamais vendu |
| **Absent d'Amadeus** | vente saisie, absente du rapport : annuler la vente ou attendre le prochain rapport |
| **Ailleurs** | le billet est déjà sur un autre jour |
| **Numéro invalide** | numéro illisible ou en double |

Pour information, sans blocage : les **billets annulés** (CANX, acceptés automatiquement) et les
**billets partenaires absents du rapport** (émis dans un autre bureau).

**Texte collé et photos : seulement les billets d'aujourd'hui** (décision du 29 octobre). La
lecture d'un texte Amadeus ou d'une photo ignore les billets émis avant aujourd'hui, pour tout le
monde, vous compris, et le dit : « N billet(s) émis avant aujourd'hui ignoré(s) : numéros ». Un
billet en retard se saisit à la main dans le formulaire, où vous choisissez la journée (ou par
« Saisir cette vente » d'un billet « Non envoyé »). Une vente directe sans nom de client est
enregistrée au nom de **« CLIENT »**.

Après des corrections, touchez « Relancer la comparaison ». Quand c'est vous qui la relancez et
qu'il ne reste aucun écart bloquant, la journée passe à **« Approuvée »**.

**Le compteur « Écarts bloquants »** ne compte que ce qui bloque encore maintenant ; les écarts
déjà réglés sont sur la ligne « Écarts réglés ». Sur téléphone, chaque écart s'affiche comme une
fiche, avec ses boutons de réponse en dessous.

## 3. Valider les corrections

Menu « À valider ». Vous y trouvez :

- les **réponses des agents** sur un coût, un numéro, un type de billet, un signe ou une annulation :
  « Approuver », ou « Rejeter » avec un motif puis « Rejeter la réponse » ;
- les billets **« Pas une vente »** (décision du 30 octobre) : un billet du rapport que personne ne
  saisira, écarté avec un motif par l'agent, par vous ou par l'autre validateur. « Approuver » : le
  billet ne bloque plus la journée ; « Rejeter » (avec un motif) : l'écart redevient ouvert. Rien
  n'est effacé : la ligne reste dans le rapport Amadeus et dans l'historique, aucune vente n'est
  créée, et le TJQ APRES ne contient pas ce billet (c'est voulu). Le compte du partenaire ne
  change pas ;
- les **frais exceptionnels de partenaires** : « Approuver », ou « Rejeter et remettre les frais
  standard ».

Vous ne pouvez pas valider votre propre réponse ni vos propres frais : l'autre personne
(comptable ou gérant) le fait.

## 4. Clôturer et rouvrir une journée

Menu « Journées », ouvrez le jour. Le cadre « Avant de clôturer » dit ce qui manque encore
(rapport non reçu, écarts ouverts, frais à valider, liste des partenaires à voir). Pour la liste
des billets partenaires absents du rapport, lisez-la puis touchez « J'ai vu la liste ».

Un billet « Pas une vente » bloque tant qu'il n'est pas approuvé (« 1 réponse attend la
validation… »). Une fois approuvé, la page de la journée et la confirmation de clôture le
listent sous **« Billets écartés (pas une vente) »**, avec son motif. Ce n'est pas la liste des
billets partenaires absents du rapport : celle-là reste à voir avec « J'ai vu la liste ». Relancer
la comparaison garde la décision tant que la ligne du rapport ne change pas.

Quand tout est réglé : « Clôturer la journée », puis « Oui, clôturer la journée ». Une journée
clôturée refuse toute modification de ses ventes, et le TJQ APRES est enregistré.

**Rouvrir (gérant seulement)** : « Rouvrir la journée », un motif (5 caractères au moins), puis
« Rouvrir la journée ». À la clôture suivante, une nouvelle version du TJQ APRES est enregistrée ;
les anciennes restent dans « TJQ APRES enregistré ».

**Annuler une vente après la clôture (gérant seulement).** Un client annule alors que la journée
est déjà clôturée : ouvrez la vente, « Annuler après clôture », donnez le motif, puis « Oui,
annuler la vente et clôturer à nouveau ». En une seule fois, l'application rouvre la journée,
annule la vente, refait la comparaison, écarte les billets de cette vente « Pas une vente » avec
le même motif (sans deuxième validation, et l'historique le dit) et clôture à nouveau avec un
nouveau TJQ APRES. Si autre chose empêche la clôture, rien n'est changé et la page dit pourquoi :
suivez alors le chemin habituel (rouvrir, annuler, relancer, clôturer). Le remboursement du
client se fait ensuite depuis son compte, comme d'habitude.

Après une vente modifiée ou annulée, le cadre « Avant de clôturer » demande de relancer la
comparaison au lieu d'afficher « Tout est réglé ».

## 5. Télécharger le TJQ APRES

Sur la page d'un jour :

- journée clôturée : « Télécharger le TJQ APRES » (même présentation que la feuille Excel
  habituelle ; les cellules corrigées sont surlignées) ;
- journée pas encore clôturée, avec rapport : « Télécharger le brouillon du TJQ APRES ».

Ou dans la Discussion : « feuille du 19 septembre », « feuille d'hier ».

La ligne de marge sous les totaux (« P.B − TOTAL DOC ») n'est que dans le fichier du gérant. Le
fichier de la comptable a les mêmes lignes, colonnes et totaux (billets, TOTAL DOC, P.B), sans la
marge ; la version enregistrée ne change pas et la comparaison avec votre feuille reste la même.

### Le bénéfice : gérant seulement

Le bénéfice (« Profit », P.B moins le coût) n'est montré qu'au **gérant** : colonnes et totaux des
journées et des ventes, page d'une vente, relecture avant confirmation, marge du TJQ APRES. La
comptable et les agents ne le voient nulle part, ni dans la Discussion. La comptable voit toujours
le P.B, le coût Amadeus et les frais des partenaires (relevés des partenaires compris).

### Les totaux : gérant et comptable

Les totaux de coût (« Coût total ») et de P.B (« P.B total ») de plusieurs ventes (une journée, un
signe, la liste des journées, le tableau de bord) ne sont montrés qu'au gérant et à la comptable.
Les agents gardent le coût et le P.B de chaque vente, et le nombre de ventes et de billets, mais
aucun total : sinon ils pourraient calculer le bénéfice. Sur la page d'une vente, le coût
s'appelle désormais « Coût de la vente ».

## 6. Partenaires et noms d'agence

Menu « Partenaires ». Quand un agent associe un nom d'agence vu dans Amadeus à un partenaire, ce
nom attend votre décision dans « Noms d'agence à valider » :

- « Valider » : ce nom sera reconnu automatiquement ensuite ;
- « Refuser » : il n'est plus proposé (« Réactiver » pour revenir en arrière) ;
- « Valider pour cet autre partenaire » : l'agent s'est trompé de partenaire.

Ouvrez un partenaire pour changer ses frais : « Nouveau tarif », « Frais par billet »,
« Applicable à partir du », « Enregistrer le tarif ».

## 7. L'équipe (gérant seulement)

Menu « Équipe ».

1. **Créer un compte** : « Ajouter un utilisateur », Nom, Numéro de téléphone, Rôle (Employé,
   Comptable ou Responsable), « Créer le compte ».
2. Un **mot de passe temporaire** s'affiche **une seule fois**. Donnez-le tout de suite à la
   personne : il marche **30 minutes**, une seule fois. Elle choisit ensuite son propre mot de passe.
3. **Lier le signe Amadeus** : ouvrez la personne, « Associer un code agent (par exemple 0004SV) »,
   « Associer ». Sans signe, l'agent ne peut pas saisir de ventes.
4. Mot de passe oublié : ouvrez la personne, « Émettre un mot de passe temporaire ». Le mot de passe
   du gérant est remis par l'administrateur de la plateforme.
5. Départ : « Désactiver ce compte ». « Changer le rôle » si besoin.

## 8. La Discussion

« Tableau de bord », puis « Discussion ». Par exemple :

- « feuille du 19 septembre » : lien vers le TJQ APRES de ce jour ;
- « qu'est-ce qui bloque ? » : les écarts ouverts, **avec le nombre par agent** (par signe) ;
- « billets de 0004SV », « billets du 19/09 », « billet 3940299439 », « billets non envoyés » ;
- comptes clients (comptable et gérant) : « solde du client Nom Client » (ce qu'il doit, son plus
  ancien impayé, ses factures impayées), « factures impayées » ou « factures en retard »,
  « situation de Nom Client » (soldes et liens vers la page et l'Excel) ; « impayés » seul
  reste la liste des partenaires ;
- « aide » : la liste complète.

Les questions libres sont lues par une IA qui **ne fait que chercher** dans l'application : elle
ne donne jamais de prix et n'enregistre rien. Ne tapez pas le téléphone ou l'e-mail d'un client.
Les messages auxquels l'application répond seule (« solde du client Nom Client », « aide »…) ne
sont jamais envoyés à l'IA, même plus tard comme contexte.

## 9. Pendant la période d'essai (2 à 4 semaines)

La comptable continue sa feuille Excel APRES comme aujourd'hui. Chaque jour clôturé, on compare
les deux feuilles.

Sur la page d'une journée **clôturée**, touchez « Comparer avec la feuille de la comptable »,
choisissez sa feuille APRES (.xlsx), puis « Comparer ». La feuille n'est pas gardée et rien n'est
modifié. Le « Résultat » donne :

- les « Lignes communes » et celles qui sont « Identiques » ;
- les « Cellules différentes » : pour chaque billet, la colonne, sa valeur et celle de
  l'application ;
- les lignes « Seulement dans sa feuille » et « Seulement dans l'application ».

Les montants sont comparés au centime ; les espaces et les majuscules ne comptent pas. Gardez
l'en-tête Amadeus en haut de sa feuille (« Report date range », « Current date »), sinon elle est
refusée.

Chaque différence est expliquée et corrigée dans la semaine. Après **10 jours ouvrés de suite**
sans différence inexpliquée, le gérant décide d'arrêter la feuille Excel quotidienne.

## 10. Le budget IA

L'application a un **budget IA par mois**. Quand il est atteint :

- les **photos d'écran** sont refusées (« Budget IA du mois atteint : collez le texte Amadeus. ») ;
- les **questions libres** de la Discussion s'arrêtent (« … je ne comprends que les demandes
  simples. »).

**Coller le texte Amadeus marche toujours**, comme les demandes simples de la Discussion
(« feuille du … », « qu'est-ce qui bloque ? », « billet … »). Le budget repart le mois suivant ;
pour le changer, voyez le propriétaire de l'application.

## 11. Comptes clients

Menu **Clients**, bouton **Comptes clients** (ou **Compte et paiements** sur la fiche d'un
client). Ce que doit un client n'est jamais saisi : l'application le calcule à partir de ses
ventes directes et de ses paiements. Les agents ne voient rien de ces pages.

- **Comptes clients** : les clients qui doivent quelque chose, qui ont un crédit, une vente à
  corriger ou une demande en attente. Le plus ancien impayé d'abord, avec son âge en jours.
  Recherche par nom, téléphone ou code.
- **Le compte d'un client** : ses ventes (P.B, payé, reste dû), ses paiements (numéro
  `RG<aamm>-<numéro>`, et sur quelles ventes chacun est allé), ses remboursements et le solde.
  Deux sortes de ventes :
  - une vente **payée au comptoir** (jamais à « Crédit ») est payée le jour même ;
  - une vente **à crédit** (à « Crédit » au moins une fois, même si son mode a changé depuis)
    est due à son P.B et n'est payée que par les paiements enregistrés. Si son mode n'est plus
    « Crédit », la ligne affiche **Dite payée au comptoir : enregistrez le paiement reçu** :
    l'argent n'a pas été enregistré. Elle reste due comme toute dette, et figurera dans une
    relance (la mention n'apparaît que sur votre page, jamais dans le texte ni la lettre envoyés
    au client) : enregistrez le paiement reçu, ou faites corriger la vente par l'agent. Une vente passée
    d'« Espèces » à « Crédit » (faute de frappe corrigée) est simplement due.

  Une vente qui attend une
  vérification dans « Ventes sans client » reste sur le compte de son ancien client (ou du
  client proposé) jusqu'à ce qu'elle soit rattachée : elle est marquée « provisoire » et ne
  figurera pas dans une relance.
- **Ventes sans client** : les ventes à crédit sont en haut, car elles changent ce qu'un client
  doit. Les ventes payées au comptoir (jamais à « Crédit ») sont dans une deuxième liste, repliée,
  « Ventes payées au comptoir » : rattachez-les quand vous avez le temps.
- **Enregistrer un paiement** : montant, mode, date, référence, reçu par. Sans rien cocher, le
  paiement va aux ventes impayées les plus anciennes ; une vente cochée est payée d'abord. Ce qui
  dépasse reste en crédit. Une vente cochée reste à ce client : pour la changer de client,
  cliquez d'abord **Retirer ce choix** sous le paiement. Si la vente a été modifiée entre-temps
  (autre nom, autre téléphone, vente partenaire), elle est alors vérifiée de nouveau comme une
  vente nouvelle.
- **Rattacher** et **Remettre à vérifier** préviennent quand des paiements sont déjà sur la
  vente : la déplacer change les deux comptes (elle sera due par le nouveau client, et l'argent
  ira aux autres ventes de l'ancien ou restera en crédit chez lui).
- **Rembourser** : un motif est obligatoire. Deux cas :
  - **le crédit du client** : au plus le crédit, moins les remboursements qui attendent le
    gérant. Si une de ses ventes à crédit a un **prix à corriger**, la part du crédit que cette
    vente pourrait encore prendre (au plus son P.B) reste bloquée jusqu'à la correction ; le
    reste peut être rendu (le message dit laquelle et combien). L'argent payé sur une vente à
    crédit annulée ou passée en vente partenaire est du vrai crédit : il peut être rendu.
  - **une vente payée au comptoir** (jamais à « Crédit ») : on rend au plus son plus haut P.B,
    moins ce qu'elle garde, moins ce qui a déjà été rendu ou attend le gérant (sur n'importe
    quel client) ; le formulaire affiche ce qui reste. Cela ne change pas le solde. Ce qu'elle
    garde : son P.B actuel (corrigez donc d'abord le P.B quand un billet est annulé, puis rendez
    la différence) ; **rien** si tous ses billets sont annulés ou si elle a été **annulée** :
    tout peut alors être rendu. Seul compte le prix resté **en fin de journée** : un prix
    corrigé le même jour est une faute de frappe, la caisse n'a pas été comptée dessus (100 000
    saisi puis corrigé à 1 000 le même jour : rien ne peut être rendu). Une annulation n'est
    pas une faute de frappe : un billet annulé ou une vente annulée ne réduit jamais ce que la
    journée a reçu (1 000 en espèces, le billet annulé et le P.B mis à 0 le même jour : 1 000
    peut être rendu). Gardez donc le billet annulé sur la vente jusqu'au remboursement : un
    billet supprimé et un P.B baissé le même jour ressemblent à une faute de frappe, et la
    somme ne pourrait plus être rendue. Une vente annulée payée
    au comptoir reste visible sur le compte,
    dans **Ventes annulées payées au comptoir**, tant qu'il reste quelque chose à rendre ou que
    quelque chose a été rendu. **Rien au comptoir pour une vente à crédit** (rendez le crédit du
    compte) ni pour une vente passée en vente partenaire (elle n'est plus à ce client).
  - Le formulaire montre l'**historique des prix** de chaque vente payée au comptoir (date, P.B,
    mode de chaque version) ; une version **corrigée le même jour : ne compte pas** est marquée.
    Vérifiez qu'un prix plus haut d'un autre jour n'était pas une faute de frappe. L'argent
    rendu doit avoir vraiment été reçu.
  - **Un prix baissé le jour même de la vente** se rend à la caisse **ce jour-là** : la caisse
    du soir est comptée sur le dernier prix de la journée, donc la différence ne peut pas être
    enregistrée plus tard comme un remboursement (pour l'application, l'argent n'a jamais été
    reçu).
  - **Prix corrigé avec l'annulation** : quand un billet est annulé (ou la vente annulée) le
    même jour avec un autre P.B que zéro, l'application ne sait pas si ce P.B est le bon prix ou
    ce qu'il faut rendre. La version est marquée ; au-delà de ce P.B, seul le gérant rend, en
    cochant la confirmation.
  - **Prix remonté après un remboursement** : de l'argent a été rendu au comptoir, puis le prix
    a été remonté un autre jour. L'application compte cette hausse comme payée au comptoir ; la
    ligne le signale et « Comptes clients » compte ces ventes : vérifiez que la différence a bien
    été encaissée, sinon faites corriger la vente.
  - **Rendu quand la vente était sur un autre client** : l'argent rendu reste enregistré sur le
    client d'alors ; la ligne le dit, avec le lien vers ce client.
  - **Si la vente change ensuite** et ne justifie plus l'argent rendu (billet rétabli, prix
    corrigé, vente passée à « Crédit »), le client doit la différence : la ligne affiche
    **Rendu au comptoir : …, dont … dû**, et ce montant est dans « Reste dû ». Si le client a
    vraiment repayé au comptoir, enregistrez le paiement reçu. Un remboursement qui attend le
    gérant ne compte pas encore.
  - **Au-delà de la limite** (le gérant seul) : quand le prix a baissé, remonté (le client a
    payé de nouveau) puis baissé encore, le gérant coche la confirmation et explique dans le
    motif. Jamais plus que la somme des hausses de prix de la vente.
- **Annuler ce paiement** : pour un paiement enregistré par erreur, avec un motif. Le paiement
  n'est ni modifié ni effacé ; il est marqué annulé. Si son argent a déjà été rendu au client, la
  page dit combien le client devra une fois l'annulation comptée.
- **À approuver** : un remboursement ou une annulation saisis par la comptable ne comptent
  qu'une fois **approuvés par le gérant** ; ceux du gérant comptent tout de suite. Le gérant
  approuve sur le compte tel qu'il est au moment d'approuver : tout est vérifié de nouveau, et
  la page dit à l'avance ce qui serait refusé et ce qu'une annulation laisserait à payer ; pour
  un remboursement au comptoir, elle montre l'historique des prix de la vente. Une approbation
  ne dépasse jamais la limite : pour cela, le gérant rejette la demande et saisit la sienne.
- **Dettes sans nom** : les ventes à crédit qui ne sont sur le compte de personne (« CLIENT »
  sans téléphone). Rattachez-les au bon client et leur dette passe sur son compte.
- **Prix à corriger** : une vente directe qui contient un billet annulé ne compte pas dans le
  solde tant que son P.B n'est pas corrigé (modifiez la vente, retirez le billet annulé), qu'elle
  soit à crédit ou payée au comptoir ; « Comptes clients » la compte aussi. Si tous ses billets
  sont annulés, l'argent payé au comptoir peut être rendu sans attendre (puis annulez la vente).

## 12. Factures des clients

Sur le compte d'un client, bouton **Créer une facture** ; la liste de toutes les factures est
**Factures** (depuis « Comptes clients »). Comptable et gérant ; les agents ne voient rien.

- **Créer une facture** : les ventes à crédit du client encore dues, la plus ancienne d'abord,
  toutes cochées ; décochez celles à ne pas facturer. Une ligne par billet ; une vente de
  plusieurs billets a un seul prix, sur son premier billet, et va entière sur la facture. La
  facture dit le total, ce qui était **déjà payé** sur ces ventes ce jour-là, et ce qui **reste à
  payer**, avant l'échéance (15 jours après la date de la facture). Numéro `FA<aamm>-<numéro>`.
- **Ce qui ne peut pas être facturé** (la page dit pourquoi, sous la liste) : une vente qui
  attend dans « Ventes sans client » (rattachez-la d'abord), une vente avec un billet annulé
  (faites corriger son prix), une vente **dite payée au comptoir** (enregistrez le paiement reçu
  ou faites-la remettre à « Crédit » : une facture ne doit pas demander de l'argent que la vente
  dit reçu), une vente sur laquelle de l'argent a été rendu au comptoir au-delà de ce qu'elle
  permet (ce n'est pas le prix d'un billet ; c'est dû sur le compte, sans facture), une vente
  déjà sur une autre facture, une vente payée au comptoir.
- **Une facture ne change jamais** : elle garde ses lignes, le nom et le téléphone du client et
  les coordonnées de l'agence tels qu'imprimés. Ce qui a été payé depuis se lit à côté, sous
  « Aujourd'hui, selon le compte du client ». **Elle ne change pas le solde** : la dette vient
  des ventes ; un paiement s'enregistre sur le compte comme d'habitude (cochez les ventes de la
  facture si le client paie cette facture).
- **Page à imprimer** : une page A4 (en-tête de l'agence, client, lignes, total, payé, reste,
  échéance, « Pour payer » : banque, Bankily, Masrvi, Sedad). Imprimez-la ou enregistrez-la en
  PDF avec le menu « Imprimer » du navigateur (Ctrl+P). Les noms en arabe s'affichent dans leur
  sens. Les pages sont numérotées quand la facture tient sur plusieurs pages.
- **Une vente facturée reste à ce client** : pour la changer de client, annulez d'abord la
  facture par un avoir. Si une vente change après la facture (prix corrigé, vente annulée,
  billet annulé, billets ou date modifiés, vente partenaire, un autre nom ou téléphone de
  client saisi sur la vente), la facture garde ses lignes et affiche **ne correspond plus aux
  ventes** avec ce qui diffère, sur la facture, le compte du client et la liste « Factures ».
  Pour remettre au client un document juste, annulez-la par un avoir et faites une nouvelle
  facture.
- **À annuler par un avoir** : une facture dont une vente ne compte plus (annulée, passée en
  vente partenaire, billet annulé en attente de son prix) ou dont les ventes demandent
  aujourd'hui moins que ce qu'elle a imprimé (prix baissé depuis, payée en tout, en partie ou pas
  du tout) n'est jamais « Payée » : elle s'affiche « À annuler par un avoir », en tête de
  « Factures » avec les impayées. Annulez-la par un avoir avant de refacturer le billet.
- **Un billet déjà sur une autre facture** (une vente annulée puis saisie de nouveau) :
  « Créer une facture » le dit en nommant l'autre facture. Vérifiez que le client ne le paiera
  pas deux fois (annulez l'autre facture par un avoir si elle est fausse), puis cochez « Je
  confirme facturer ce billet de nouveau » pour continuer.
- **« client changé sur la vente »** sur le compte : une vente retenue sur ce client par un
  paiement coché ou une facture porte maintenant un autre nom ou téléphone. Elle reste sur ce
  compte tant que le choix ou la facture compte ; retirez le choix (ou annulez la facture par
  un avoir) pour qu'elle aille au bon client.
- **Annuler par un avoir** : sur la page de la facture, avec un motif (imprimé sur l'avoir).
  L'avoir annule toute la facture (numéro `AV<aamm>-<numéro>`) et libère ses ventes. Celui de
  la comptable attend le gérant dans **À approuver** ; celui du gérant compte tout de suite.
  L'avoir ne change pas ce que le client doit. Il s'imprime comme une facture.

## 13. Factures impayées, situation de client, alertes

Comptable et gérant ; les agents ne voient rien.

- **Factures impayées** (depuis « Comptes clients » ou « Factures ») : les factures encore dues
  aujourd'hui, **par client**, avec la date, l'échéance, le total, ce qui est **payé
  aujourd'hui**, ce qui **reste aujourd'hui** et les jours de retard, un total par client et le
  total général. « Reste aujourd'hui » vient du compte du client (un paiement reçu depuis la
  facture est déduit), jamais du total imprimé. Une vente encore en attente de vérification
  (« Ventes sans client ») n'y compte pas. Une vente **dite payée au comptoir** sans paiement
  enregistré porte la mention. Si une facture demande aujourd'hui **plus** que ce qu'elle
  affichait comme reste, sa ligne porte « reste plus élevé que sur la facture » : le total suit
  le chiffre d'aujourd'hui. Les raisons possibles : un prix augmenté depuis, un paiement annulé
  depuis, ou une vente à crédit plus ancienne rattachée au client depuis, qui a pris le paiement
  (les paiements vont d'abord aux ventes les plus anciennes). Quand c'est le prix d'une vente
  de la facture qui a changé, la ligne porte aussi « prix modifié ». Une ligne dit aussi
  combien de ventes en attente de vérification ne sont pas comptées. Les factures **à annuler par un avoir**, ou
  dont l'annulation attend le gérant, sont à part, sous leur propre titre, hors des totaux : ne
  les envoyez pas en relance. Version à imprimer (A4) et fichier Excel.
- **Situation de client** (bouton sur le compte du client) : sur la période choisie (par défaut
  tout le compte jusqu'à aujourd'hui), le solde au début, chaque vente, paiement, remboursement
  et annulation de paiement dans l'ordre des dates avec le solde après chaque ligne, le solde à
  la fin, puis les factures en cours. Le solde est toujours celui du compte à la même date :
  aujourd'hui, celui de la page du compte. Une vente payée au comptoir apparaît deux fois (la
  vente, puis « Payé au comptoir le jour de la vente »). Un client fusionné : tout son groupe.
  Une vente avec un billet annulé n'y figure pas tant que son prix n'est pas corrigé. Un
  remboursement ou une annulation de paiement qui attendait le gérant est daté du **jour de sa
  validation** ; un remboursement saisi par le gérant avec une date passée est daté du **jour
  où il a été saisi** (comme une annulation de paiement), pour ne pas changer une période déjà
  imprimée. La page du compte, elle, le compte à la date saisie. Attention : cela ne vaut que
  pour une période qui se termine **avant** le jour de la saisie. Une situation qui contient ce
  jour-là (par exemple une période jusqu'à aujourd'hui, imprimée le matin) peut se réimprimer
  autrement plus tard le même jour, avec le remboursement en plus et un autre solde de fin ;
  imprimez de nouveau la situation après avoir saisi un remboursement avec une date passée. Les périodes passées sont recalculées à partir des ventes telles qu'elles sont
  aujourd'hui : un prix corrigé, une vente annulée ou déplacée plus tard change aussi les
  périodes d'avant (la page, l'A4 et l'Excel le disent). Une situation compte au plus
  **2 000 lignes** : au-delà, choisissez une période plus courte (sans dates, la page commence
  assez tard pour les montrer et le dit ; sa version A4 et son Excel montrent la même
  période). Une période qui finit avant le 1er janvier 2020
  est refusée. Sur la page, une vente **provisoire** (en attente de vérification) montre ses billets ; sur la
  version A4 et l'Excel, que le client peut recevoir, elle garde son montant mais montre
  « vente à vérifier » à la place des billets et des passagers. Dans l'Excel, les factures en
  cours ont une colonne « Statut ». Version à imprimer (A4) et fichier Excel ; les noms en arabe
  s'affichent dans leur sens.
- **Alertes** sur le tableau de bord : le nombre de factures **échues**, à **échéance dans 3
  jours**, **à annuler par un avoir**, et de remboursements, annulations de paiement et avoirs
  **en attente du gérant**. Les chiffres seulement ; les noms sont sur les pages. Si un compte
  client ne peut pas être calculé, ou si la base de données refuse la lecture, le tableau de
  bord s'ouvre quand même, sans ces alertes.
- **Préparer une relance** (bouton sur le compte du client, ou lien à côté du client dans
  « Factures impayées ») : l'application **prépare** le texte, elle **n'envoie rien** (ni
  e-mail, ni SMS, ni appel). Vous copiez le texte (cliquez dedans, Ctrl+A, Ctrl+C) ou imprimez
  la lettre (A4), puis vous l'envoyez vous-même. La relance reprend les factures impayées du
  client avec, pour chacune, le numéro, la date, l'échéance, le retard et **ce qui reste dû
  aujourd'hui** (jamais le total imprimé), les factures échues d'abord, puis le total. Elle
  laisse de côté les factures **à annuler par un avoir** et celles dont l'annulation attend le
  gérant (la page les liste à part), et toute vente **en attente de vérification**. Une vente
  **dite payée au comptoir** garde sa ligne ; la mention « Dite payée au comptoir : enregistrez
  le paiement reçu » est sur votre page seulement (pas dans le texte ni la lettre) : vérifiez
  avec l'agent avant d'envoyer. La page dit aussi le solde du compte et ce qu'il doit en dehors
  de ces factures (ventes non facturées, argent rendu au comptoir), que la relance ne demande
  pas, même quand il n'y a rien à relancer. Un client sans facture à relancer : « Rien à
  relancer » ; si ses factures impayées sont seulement mises à part (à annuler, avoir en
  attente), voyez la liste « Pas dans la relance ».

## 14. Le résumé du matin (tableau de bord)

En haut du tableau de bord, « Résumé du matin » montre la journée d'**hier** (le jour du
calendrier d'avant, même un lundi : c'est alors le dimanche), comparée à avant-hier.

- Au-dessus, le bloc **« Aujourd'hui »** donne les ventes saisies aujourd'hui : le gérant voit
  ventes, billets, P.B total, coût, profit et marge (P.B moins coût, comme sur la page de la
  journée) ; la comptable voit ventes, billets et P.B total ; les agents ne le voient pas.
- **Le gérant** y voit les chiffres de « Bilan des ventes » pour ce jour : ventes, billets,
  remboursements s'il y en a, P.B, coût Amadeus, profit et marge. Le lien « Bilan des ventes
  d'hier » ouvre le détail.
- **La comptable** y voit le nombre de ventes et le « P.B total » d'hier et d'avant-hier, comme
  sur la liste des journées ; jamais le coût, le profit ni la marge. Le lien ouvre la journée
  d'hier.
- **Les agents** ne voient pas ce bloc.
- « **Provisoire** » : hier n'est pas encore clôturé, les chiffres peuvent encore changer.
  « Aucune vente hier. » quand personne n'a vendu ce jour-là.
- **À suivre**, pour le gérant et la comptable : les factures clients échues (nombre et reste
  dû), les partenaires en retard (nombre et montant de leur plus ancienne période due), les
  journées non clôturées (nombre et la plus ancienne, avec le lien pour la clôturer) et les
  écarts en attente (ouverts ou répondus). Chaque ligne mène à sa page.
- Si la base de données refuse une lecture, le tableau de bord s'ouvre quand même, sans ce
  bloc.
## 15. Créances par ancienneté et encaissements

Comptable et gérant (menu, à côté de « Bilan des ventes ») ; les agents ne voient rien. Aucune
de ces pages ne montre un coût, un profit ou une marge.

- **Créances par ancienneté** (« Ce qu'on nous doit, par ancienneté ») : à la date choisie
  (aujourd'hui par défaut, jamais dans le futur ni avant 2020), ce que chaque client et chaque
  partenaire doit, réparti en **0 à 15 jours, 16 à 30, 31 à 60 et plus de 60 jours**, avec un
  total par ligne et par colonne. L'âge se compte depuis le **jour de chaque dette** (le jour de
  la vente, d'une ligne, d'un remboursement à rendre, du solde d'ouverture d'un partenaire).
  Les paiements paient d'abord les dettes **les plus anciennes** : ce qui reste dû est le plus
  récent. L'argent rendu au comptoir au-delà de ce que la vente permet se compte depuis le jour
  où il a été rendu. Un partenaire désactivé reste listé (ce qu'il doit reste dû), marqué
  « inactif ». Le total d'un client est exactement le solde de son compte ; un client fusionné est
  sur le client gardé ; « Dettes sans nom » regroupe les ventes à crédit sans client. Un client
  **en crédit** et un partenaire à qui **l'agence doit** de l'argent sont listés à part, jamais
  déduits des colonnes. Une vente avec un billet annulé ne compte pas tant que son prix n'est
  pas corrigé. Une date passée est recalculée à partir des ventes telles qu'elles sont
  aujourd'hui. Fichier Excel.
- **Encaissements** : sur la période choisie (aujourd'hui, cette semaine, ce mois, le mois
  dernier ou des dates), l'argent reçu **par mode de paiement** et **par jour** : les paiements
  des clients (« RG… »), les ventes payées au comptoir (comme le compte du client les lit :
  ce que la vente garde, plus ce qui a été rendu au comptoir dans sa limite ; le prix resté en
  fin de journée, puis chaque hausse, le jour où elle est saisie ; un prix baissé puis remonté
  sans argent rendu n'est pas reçu deux fois ; ce qui a été rendu au-delà de la limite est dû
  par le client (son compte et « Créances par ancienneté ») ; une vente qui a été sur
  « Crédit » n'est payée que par ses paiements enregistrés) et les paiements des
  partenaires. **L'argent rendu aux clients** a sa propre colonne, puis le **net**. Ne sont pas
  comptés, et sont signalés : un paiement annulé, un remboursement qui attend le gérant, une
  **vente au comptoir annulée** pour ce qui n'a pas été rendu (« Ventes annulées sans
  remboursement » : rien ne montre que cet argent a été gardé), et les **ajustements
  partenaires** approuvés de la période (« Ajustements partenaires à vérifier », en plus et en
  moins) : un paiement partenaire saisi par erreur se corrige par un ajustement, et le paiement
  reste dans les totaux. Une vente au comptoir avec un billet annulé est signalée pour que son
  prix soit corrigé. Les chiffres sont lus sur les ventes telles qu'elles sont aujourd'hui : une
  vente au comptoir passée plus tard en « Crédit » quitte son jour d'origine. Fichier Excel.

## 16. Conseil de la semaine (gérant seulement)

Depuis **« Bilan des ventes »**, le lien **« Conseil de la semaine (IA) »** ouvre une page où le
gérant peut cliquer **« Demander le conseil de la semaine »**. L'IA donne 3 à 5 observations
courtes sur la **dernière semaine complète** (du lundi au dimanche), comparée à la semaine d'avant.

- **Ce que l'IA reçoit** : uniquement des totaux (ventes, billets, P.B, coût, commission, profit,
  marge, remboursements), par jour de la semaine, par code de compagnie, et les ventes directes et
  partenaires en deux totaux. **Aucun nom** de client, de passager, d'agent ou de partenaire,
  aucun numéro de billet, aucun PNR.
- **Ce n'est qu'un conseil** : la page le dit (« Conseil généré par l'IA à partir des totaux de
  la semaine. À vérifier avant toute décision. »), avec la semaine et l'heure. L'IA ne propose
  **jamais de prix** ; une réponse qui en propose un, ou qui donne un chiffre absent des totaux,
  n'est pas gardée.
- **Une fois par semaine** : redemander la même semaine affiche le conseil déjà reçu, sans
  nouvel appel. Le gérant peut le **régénérer une seule fois**.
- Le conseil compte dans le **budget IA** (comme la Discussion). Budget atteint, IA coupée ou
  en panne : la page le dit et rien n'est enregistré.
- Si une journée de la semaine n'était pas clôturée, le conseil est marqué **« Provisoire »**.
- Le comptable et les agents ne voient ni la page ni le lien (elle contient le profit).

## 17. Soldes d'ouverture (le premier jour)

Ce que chaque client devait **avant** l'application, l'ancien logiciel ne pouvant pas donner la
liste de ses factures impayées.

- **Le premier jour**, pour chaque client qui devait encore de l'argent : ouvrez son compte
  (« Comptes clients », puis le client), section **« Solde d'ouverture »**. Tapez **un seul
  montant** (par exemple `45 000`) et **la date** à laquelle il était dû (par exemple le
  1er janvier), avec une note si vous voulez (elle reste sur vos pages, jamais sur un document
  pour le client). Pas de numéro de facture, pas de billet : c'est **un total**, sans détail.
- Un client qui n'a encore **aucune vente** dans l'application : dans « Clients », section
  **« Nouveau client »**, tapez son nom (et son téléphone si vous l'avez), puis « Créer le
  client » ; ouvrez ensuite son compte pour saisir son solde. Si un client du même nom (et du
  même téléphone) existe déjà, l'application l'affiche au lieu d'en créer un deuxième, y compris
  quand ce nom et ce téléphone sont ceux d'un client fusionné dans un autre (c'est alors le
  client gardé qui s'affiche). Si ce client n'a pas de téléphone, le numéro tapé n'est pas
  enregistré et la page le dit : ajoutez-le avec « Modifier » s'il est le sien. Sa prochaine
  vente saisie sous ce nom lui est rattachée.
- **Ventes déjà saisies.** Si le client a déjà dans l'application des ventes datées du jour du
  solde ou avant, l'application le dit (leur nombre et leur total : « Ces ventes sont déjà dans
  le compte : ne les comptez pas deux fois ») et demande de cocher une case de confirmation
  avant d'enregistrer.
- **Le gérant approuve.** Le solde saisi par la comptable est « en attente du gérant » et ne
  compte pas tant qu'il n'est pas approuvé (il est dans « À approuver » et dans le compteur du
  tableau de bord). Celui que le gérant saisit compte tout de suite. Le gérant peut le refuser
  (avec un motif d'au moins 5 caractères) ; un autre solde peut alors être saisi. Pour
  approuver, la note est libre (même courte, ou vide). Tant qu'un solde attend le gérant, le
  crédit du client qu'il prendrait ne peut pas être rendu.
- **Un seul par client.** Une erreur sur un solde qui compte : le gérant l'**annule** avec un
  motif (rien n'est effacé), puis le bon montant est saisi. Sur un client fusionné, saisissez
  le solde sur le client gardé ; si deux clients avaient chacun un solde avant d'être fusionnés,
  les deux comptent sur le client gardé.
- **Ce qu'il change.** Le solde d'ouverture est une dette du client à sa date : le solde du
  compte l'inclut. Il compte à partir du moment où il est saisi par le gérant, ou approuvé par
  le gérant s'il a été saisi par la comptable. **Les paiements déjà enregistrés avant ce moment
  ne changent pas de ventes** : ils restent sur les ventes qu'ils payaient, une facture « Payée »
  le reste (elle ne redevient ni due, ni échue, ni dans une relance). Ce qui leur restait (le
  crédit du client) paie le solde d'ouverture : il n'y a jamais un crédit à côté d'une dette.
  Par exemple, un client qui avait payé 12 000 pour une vente de 10 000 et devait 5 000 avant
  l'application doit 3 000 : s'il paie ces 3 000, son compte est soldé. Les paiements
  enregistrés **après** vont d'abord à lui (la dette la plus ancienne), puis aux ventes, même
  si on leur donne une date passée ; un paiement pour lequel on coche des ventes paie ces
  ventes. Dans la « Situation de client », la ligne « Solde d'ouverture au … » (sa date) est placée
  au jour où il a commencé à compter (saisi par le gérant, ou approuvé par lui), jamais avant :
  une situation déjà imprimée pour une période passée reste la même après l'approbation. Une
  période qui commence après ce jour le reprend dans « Solde au début ». Pour l'ancienneté de
  la dette, c'est toujours sa date à lui qui compte. Dans
  « Factures impayées », il est à part (« Soldes d'ouverture (hors factures) ») : ce n'est pas
  une facture, il n'est ni dans le total des factures ni dans une relance (la page de la
  relance dit seulement combien il reste dû dessus). Il n'a ni coût ni bénéfice et n'entre
  jamais dans le bilan des ventes.
