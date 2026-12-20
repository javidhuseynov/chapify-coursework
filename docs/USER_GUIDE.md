# Chapify user guide

Chapify lets you print a document without help from staff: you upload a PDF, choose how it
should be printed, pay the shown price and collect your printout when the print job is completed.
You can also scan a paper document at a printer and get a digital copy, more printed copies, or both.

The application runs in a web browser. Locally it is at http://127.0.0.1:8000/.

## 1. Create an account and log in

1. Open Chapify. Every page first shows the log-in screen; choose **Create an account**.
2. Enter a username, your email address and a password (twice). Chapify rejects passwords that
   are too short, too common, only numbers or too similar to your username.
3. Chapify emails you a 6-digit code. Enter it to finish: this proves the address is yours.
   You then see your **Home** page.

**Logging in** takes two steps: your username and password, then the 6-digit code that Chapify
emails you (valid for 10 minutes, usable once). **Send a new code** on the code page replaces it
if the email does not arrive. Someone who only knows your password cannot log in.

After logging in, Chapify decides from your account which pages you see: students get
**Print a document**, **Scan a paper document**, **Home** and **My requests**; administrators get the operations pages
described in the administrator guide. Both have **Account** (change your password) and
**Prices and help**.

If you enter a wrong password 5 times in a row, logging in is blocked for 15 minutes for your
username from that computer, even with the correct password. Wait and try again.

Your session ends when you close the browser or after 8 hours. Use **Log out** (bottom of the side menu, or under **Menu** on a phone) on shared computers.

## 1a. Public printers and your organisation's printers

Chapify printers stand in shopping centres, shops, stations, universities and companies in
Lithuania, Latvia and Estonia.

- Everyone can use the **public printers**.
- If you study or work at an organisation that uses Chapify, register with your organisation
  email address (for example `name@stud.vu.lt`). Chapify sends a confirmation link to that
  address; open it while logged in and you can also use your organisation's printers. If you
  registered with another address, the **Account** page shows the status of your membership and
  a **Send confirmation link** button when your address belongs to an organisation.
- The **Account** page shows whether you are a regular or organisational customer and lets you
  leave the organisation.

## 2. Upload a document

1. Choose **Print a document**. The steps *Document, Settings, Pay, Print* are shown at the top.
2. Drop your PDF on the upload area (or click it to choose a file). Your browser shows the
   document under **Check your document**, so you can page through it and make sure it is the
   right file. Nothing is uploaded yet; **Choose another file** starts again.
3. Press **Continue to settings** to upload it.

Rules for the file:

| Rule | Why |
|---|---|
| PDF only | The number of pages can be counted exactly. Save Word documents as PDF first. |
| Maximum 5 MB | Keeps uploads fast. |
| Maximum 500 pages | Very large jobs need staff assistance. |
| No password protection | Chapify must be able to open the file to print it. |

If the file is rejected, the page tells you why (for example "The file is not a valid PDF
document" for a renamed photo).

## 3. Choose print settings and see the price

Chapify shows the number of pages it counted in your PDF (you cannot change it) and shows the
document next to the settings. Choose:

- **Printer**: where you will collect the copies. The list is grouped by city and country and
  shows public printers and your organisation's printers; a printer that is busy or offline is
  marked, and your job waits for it. Chapify suggests the printer you used last.
- **Pages**: **All pages**, or **Only these pages** and type page numbers and ranges separated by
  commas, for example `1-3, 5, 8-10`. Use the page numbers shown in the document viewer. Pages are
  printed in document order, each once; under the box Chapify says how many pages you selected or
  what is wrong with the selection (for example a page that does not exist).
- **Copies** (1 to 100)
- **Color**: black and white or color
- **Paper size**: A4 or A3
- **Sides**: one-sided or double-sided

The estimated price updates as you choose. Press **Continue to payment** (the server calculates
the final price; **Not now** keeps the upload without creating a request). The price is

`selected pages x copies x 0.10 EUR x color (B/W 1.0, color 2.0) x paper (A4 1.0, A3 1.8) x sides (one-sided 1.0, double-sided 0.9)`

Example: a 10-page PDF, 2 copies, color, A4, one-sided costs 10 x 2 x 0.20 = **4.00 EUR**; only
pages 1-5 of it cost 2.00 EUR. The full price list is on **Prices and help**.

## 3a. Scan a paper document

1. Go to the printer and choose **Scan a paper document**. Choose that printer from the list
   (only printers with a scanner are listed) and press **Start scanning**.
2. Put your pages on the scanner. On the printer's screen choose your scan (*Scan #… for your
   username*) and start it. The Chapify page waits and moves on by itself when the scan arrives.
   A scan not done within 30 minutes is cancelled; **Cancel scan** stops it earlier.
3. The **Scan settings** page shows your scanned pages. Under **What do you need?** choose:
   - **Digital copy (PDF)**: you download the scan; nothing is printed.
   - **Printed copies**: copies are printed (choose pages, copies, color, paper and sides).
   - **Printed copies and a digital copy**: both.
   You can also choose which pages you want, as above.
4. Pay as usual. Scanning costs **0.05 EUR per scanned page**; printed copies cost the normal
   price on top. Example: scanning 4 pages and printing 2 black-and-white A4 copies costs
   0.20 + 0.80 = 1.00 EUR. The payment page lists both parts.
5. A digital copy can be downloaded from the request page (**Download PDF**) as soon as the payment
   is confirmed, for 24 hours. It contains the pages you selected. Printed copies come out of the
   printer where you scanned.

## 4. Pay

1. On the payment page check the job slip and press **Pay … EUR**.
2. You are taken to the payment provider's page (**Chapify Pay**, a separate site). It runs in
   *test mode*: enter a **test card**, for example `4242 4242 4242 4242`, any name, any future
   expiry date (MM/YY) and any 3-digit security code, and press **Authorise**. The amount is only
   **reserved** on your card: it is charged when your request is finished, and only for what you
   received. The list of test cards is
   under *Test card numbers* on that page; `4000 0000 0000 9995` shows a declined payment.
3. After a successful payment you return to Chapify automatically. After a declined payment the
   provider shows the reason; press **Return to the merchant**. **Cancel and return to Chapify**
   leaves without paying.

- **Paid**: your request becomes *Payment confirmed* and a print job is placed in the queue.
- **Declined**: your request becomes *Payment rejected*. You have not been charged. Press
  **Try payment again** or **Cancel request**.
- If Chapify says the payment service *has not confirmed the payment yet*, the request page
  updates by itself as soon as the provider reports the result.

Chapify never sees or stores card details. Until a payment is confirmed you can still
**Change settings** (the price is recalculated) or **Cancel request**.

## 5. Follow your print job

**Home** lists requests in progress and recently finished ones. **My requests** lists all of
them; choose **View** (or **Pay** for unpaid ones). The request page shows the job slip, a
progress timeline with times, the print job and the payment. Request statuses:

| Request status | Meaning |
|---|---|
| Awaiting payment | Created, not paid yet |
| Payment rejected | The gateway declined the payment; you may try again |
| Payment confirmed | Paid; the print job is queued or printing |
| Completed | Printed; collect your printout (for a digital copy only: ready to download) |
| Failed | The printer had a problem (for example a paper jam); you pay only for the printed pages |
| Cancelled | Cancelled by you, or not paid within 24 hours |

The print job shows *Queued*, *In progress*, *Completed* or *Failed* (with the reason).

**If the printer stops part-way** (for example a paper jam after 8 of 10 pages), the request page
says how many pages were printed. You are charged only for those pages; the rest of the reserved
amount is released. Press **Print the remaining 2 pages** to create a new request for exactly the
missing pages (it continues where the printer stopped) and pay for them. While the printer still
reports the problem (or is offline, or has too little paper), the payment page explains it and you
cannot pay yet; pay once it is fixed, or **Change settings** to choose another printer.

**Scans:** a paid digital copy is emailed to you as a PDF and can also be downloaded from the
request page for 24 hours.

**My requests** can be searched by request number or file name and filtered by status.

## 6. Your data

- You can only ever see your own requests and payments.
- The preview before uploading is shown by your own browser; the file leaves your computer only
  when you press **Continue to settings**.
- Your uploaded file is deleted as soon as it has been printed or the request is cancelled.
  A scan with a digital copy is kept for 24 hours so that you can download it, then deleted.
  Unpaid requests are cancelled after 24 hours and their files deleted. If a print job fails,
  the file is kept for up to 24 hours so that staff can retry it.
- The request record (file name, settings, price, status) stays in your history.
