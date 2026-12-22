import { HttpEventType } from '@angular/common/http'
import { Injectable, inject } from '@angular/core'
import {
  EMPTY,
  Observable,
  Subject,
  catchError,
  defer,
  mergeMap,
  retry,
  switchMap,
  tap,
  throwError,
  timer,
} from 'rxjs'
import { DocumentService } from './rest/document.service'
import {
  FileStatus,
  FileStatusPhase,
  WebsocketStatusService,
} from './websocket-status.service'

@Injectable({
  providedIn: 'root',
})
export class UploadDocumentsService {
  private documentService = inject(DocumentService)
  private websocketStatusService = inject(WebsocketStatusService)

  private readonly queue = new Subject<{ file: File; status: FileStatus }>()
  private resumeAt = 0

  constructor() {
    this.queue
      .pipe(mergeMap(({ file, status }) => this.uploadOne(file, status), 3))
      .subscribe()
  }

  private readonly uploadsStartedSubject = new Subject<File[]>()

  public uploadFiles(files: Iterable<File>) {
    const started: File[] = []
    for (const file of files) {
      this.uploadFile(file)
      started.push(file)
    }
    if (started.length) this.uploadsStartedSubject.next(started)
  }

  public onUploadsStarted() {
    return this.uploadsStartedSubject.asObservable()
  }

  public uploadFile(file: File) {
    const status = this.websocketStatusService.newFileUpload(file.name)
    status.phase = FileStatusPhase.QUEUED
    status.message = $localize`Queued`
    this.websocketStatusService.statusChanged()
    this.queue.next({ file, status })
  }

  private uploadOne(file: File, status: FileStatus) {
    const formData = new FormData()
    formData.append('document', file, file.name)
    formData.append('from_webui', 'true')

    const send = (): Observable<unknown> =>
      defer(() => {
        const wait = this.resumeAt - Date.now()
        if (wait > 0) return timer(wait).pipe(switchMap(send))

        if (!status.taskId) {
          status.phase = FileStatusPhase.STARTED
          status.message = $localize`Connecting...`
          this.websocketStatusService.statusChanged()
        }
        return this.documentService.uploadDocument(formData).pipe(
          tap((event) => {
            if (event.type === HttpEventType.UploadProgress) {
              status.updateProgress(
                FileStatusPhase.UPLOADING,
                event.loaded,
                event.total
              )
              status.message = $localize`Uploading...`
              this.websocketStatusService.statusChanged()
            } else if (event.type === HttpEventType.Response) {
              const taskId = event.body['task_id'] ?? event.body.toString()
              if (!status.taskId) {
                status.taskId = taskId
                status.message = $localize`Upload complete, waiting...`
                this.websocketStatusService.statusChanged()
              }
            }
          })
        )
      })

    return send().pipe(
      retry({
        count: 3,
        delay: (error, attempt) => {
          if (
            status.taskId ||
            ![0, 429, 500, 502, 503, 504].includes(error.status)
          ) {
            return throwError(() => error)
          }
          let delay = 1000 * 2 ** attempt
          if (error.status === 429) {
            const header = error.headers?.get('Retry-After')
            if (header) {
              const wait = /^\d+$/.test(header)
                ? Number(header) * 1000
                : Date.parse(header) - Date.now()
              if (Number.isFinite(wait)) delay = Math.max(delay, wait)
            }
            this.resumeAt = Math.max(this.resumeAt, Date.now() + delay)
          }
          status.phase = FileStatusPhase.QUEUED
          status.message = $localize`Waiting to retry...`
          this.websocketStatusService.statusChanged()
          return timer(delay)
        },
      }),
      catchError((error) => {
        this.websocketStatusService.fail(
          status,
          error.status === 400
            ? error.error?.document
            : $localize`HTTP error: ${error.status} ${error.statusText}`
        )
        return EMPTY
      })
    )
  }
}
