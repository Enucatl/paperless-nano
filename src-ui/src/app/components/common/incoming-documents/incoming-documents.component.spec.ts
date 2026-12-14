import { ComponentFixture, TestBed } from '@angular/core/testing'
import { BehaviorSubject } from 'rxjs'
import { IncomingDocument } from 'src/app/data/incoming-document'
import { IncomingDocumentService } from 'src/app/services/rest/incoming-document.service'
import { WebsocketStatusService } from 'src/app/services/websocket-status.service'
import { environment } from 'src/environments/environment'
import { IncomingDocumentsComponent } from './incoming-documents.component'

describe('IncomingDocumentsComponent', () => {
  const queued: IncomingDocument = {
    id: 'df9f3ee1-8d48-4600-b0c7-99a8c7b0cc34',
    title: 'New scan',
    original_filename: 'scan.pdf',
    received: '2026-12-14T16:00:00Z',
    status: 'queued',
    file_size: 1000,
    can_download: true,
    can_preview: true,
  }
  const url = `${environment.apiBaseUrl}incoming_documents/${queued.id}/`
  let fixture: ComponentFixture<IncomingDocumentsComponent>
  let incoming: BehaviorSubject<IncomingDocument[]>
  let view: HTMLElement

  beforeEach(() => {
    incoming = new BehaviorSubject<IncomingDocument[]>([])
    TestBed.configureTestingModule({
      imports: [IncomingDocumentsComponent],
      providers: [
        {
          provide: WebsocketStatusService,
          useValue: { onIncomingDocuments: () => incoming },
        },
        {
          provide: IncomingDocumentService,
          useValue: {
            getDownloadUrl: () => url + 'download/',
            getPreviewUrl: () => url + 'preview/',
          },
        },
      ],
    })
    fixture = TestBed.createComponent(IncomingDocumentsComponent)
    view = fixture.nativeElement
    fixture.detectChanges()
  })

  it('shows a queued scan with its original and an on-demand preview', () => {
    incoming.next([queued])
    fixture.detectChanges()

    expect(view.textContent).toContain('New scan')
    expect(view.textContent).toContain('scan.pdf')
    expect(view.textContent).toContain('Queued')
    expect(view.querySelector('time')?.dateTime).toBe(queued.received)
    expect(view.querySelector('a')?.href).toBe(url + 'download/')
    expect(view.querySelector('object')).toBeNull()

    view.querySelector('button')?.click()
    fixture.detectChanges()
    expect(view.querySelector('object')?.data).toBe(url + 'preview/')
  })

  it('shows a failed scan without unavailable actions and removes disappeared scans', () => {
    incoming.next([
      { ...queued, status: 'failed', can_download: false, can_preview: false },
    ])
    fixture.detectChanges()

    expect(view.textContent).toContain('Failed')
    expect(view.querySelector('a, button, object')).toBeNull()

    incoming.next([])
    fixture.detectChanges()
    expect(view.querySelector('section')).toBeNull()
  })
})
