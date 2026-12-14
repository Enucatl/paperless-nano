import { HttpClient } from '@angular/common/http'
import { inject, Injectable } from '@angular/core'
import { EMPTY, expand, map, Observable, reduce } from 'rxjs'
import { environment } from 'src/environments/environment'
import { IncomingDocument } from '../../data/incoming-document'
import { Results } from '../../data/results'

interface IncomingDocumentPage extends Results<IncomingDocument> {
  next: string | null
}

@Injectable({ providedIn: 'root' })
export class IncomingDocumentService {
  private readonly http = inject(HttpClient)
  private readonly url = `${environment.apiBaseUrl}incoming_documents/`

  getDownloadUrl(id: string): string {
    return `${this.url}${id}/download/`
  }

  getPreviewUrl(id: string): string {
    return `${this.url}${id}/preview/`
  }

  list(): Observable<IncomingDocument[]> {
    return this.http.get<IncomingDocumentPage>(this.url).pipe(
      expand((page) =>
        page.next
          ? this.http.get<IncomingDocumentPage>(
              this.url + new URL(page.next, document.baseURI).search
            )
          : EMPTY
      ),
      reduce(
        (documents: IncomingDocument[], page) => documents.concat(page.results),
        []
      ),
      map((documents) => [
        ...new Map(
          documents.map((document) => [document.id, document])
        ).values(),
      ])
    )
  }
}
