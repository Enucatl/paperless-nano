import { AsyncPipe, DatePipe } from '@angular/common'
import { Component, inject, signal } from '@angular/core'
import { SafeUrlPipe } from 'src/app/pipes/safeurl.pipe'
import { IncomingDocumentService } from 'src/app/services/rest/incoming-document.service'
import { WebsocketStatusService } from 'src/app/services/websocket-status.service'

@Component({
  selector: 'pngx-incoming-documents',
  templateUrl: './incoming-documents.component.html',
  imports: [AsyncPipe, DatePipe, SafeUrlPipe],
})
export class IncomingDocumentsComponent {
  private readonly status = inject(WebsocketStatusService)
  protected readonly incomingService = inject(IncomingDocumentService)
  protected readonly documents = this.status.onIncomingDocuments()
  protected readonly previewId = signal<string | null>(null)

  protected readonly statusLabels: Record<string, string> = {
    queued: $localize`Queued`,
    waiting: $localize`Waiting`,
    running: $localize`Processing`,
    prepared: $localize`Finalizing`,
    attention: $localize`Needs attention`,
    failed: $localize`Failed`,
    rejected: $localize`Rejected`,
  }

  protected togglePreview(id: string) {
    this.previewId.update((current) => (current === id ? null : id))
  }
}
