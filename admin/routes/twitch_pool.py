"""Authenticated controls for paid preparation of user-supplied Twitch accounts."""
from fastapi import APIRouter, Request, Form, HTTPException
from fastapi.responses import RedirectResponse

from admin.auth import get_csrf_token, validate_csrf_token, translate
from admin.templating import templates
from admin.services import twitch_pool as pool
from admin.services.offer_import import make_account
from admin.routes.lots import restart_cardinal

from plugins.providers import smm

router = APIRouter()
REVIEW_ERRORS = {'tp_stale','tp_mapping_error','tp_retry_invalid','tp_retry_rejected','tp_error_review'}


def csrf(token: str) -> None:
    if not validate_csrf_token(token):
        raise HTTPException(status_code=403)


@router.get('/')
def dashboard(request: Request, error: str = '', saved: bool = False):
    # Only localized, allowlisted errors may be displayed; never reflect account input.
    errors = {'tp_invalid', 'tp_accounts_invalid', 'tp_duplicate', 'tp_mapping_error', 'tp_save_failed'}
    pools = pool.pools()
    for item in pools:
        item['inventory'] = pool.ready_inventory(item)
    return templates.TemplateResponse(request=request, name='twitch_pool.html', context={
        'request': request, 'pools': pools, 'panels': smm.options(), '_': translate, 'csrf_token': get_csrf_token(),
        'error': error if error in errors | REVIEW_ERRORS else '', 'saved': saved,
    })


@router.post('/save')
def save(title: str = Form(...), provider: str = Form(...), service: str = Form(...),
         quantity: int = Form(...), minimum: int = Form(...), enabled: bool = Form(False),
         native_offer_id: int = Form(0), native_sync: bool = Form(False),
         csrf_token: str = Form('')):
    csrf(csrf_token)
    try:
        pool.configure(make_account().id, title, provider, service, quantity, minimum, enabled,
                       native_offer_id=max(0, native_offer_id), native_sync=native_sync)
        restart_cardinal()
    except ValueError as exc:
        code = str(exc) if str(exc) in ('tp_invalid', 'tp_mapping_error') else 'tp_save_failed'
        return RedirectResponse('/twitch/?error='+code, status_code=303)
    except Exception:
        return RedirectResponse('/twitch/?error=tp_save_failed', status_code=303)
    return RedirectResponse('/twitch/?saved=true', status_code=303)


@router.post('/accounts')
def accounts(pool_id: int = Form(...), accounts: str = Form(...), csrf_token: str = Form('')):
    csrf(csrf_token)
    try:
        pool.import_accounts(pool_id, accounts)
    except ValueError as exc:
        return RedirectResponse('/twitch/?error='+str(exc), status_code=303)
    except Exception:
        return RedirectResponse('/twitch/?error=tp_save_failed', status_code=303)
    return RedirectResponse('/twitch/?saved=true', status_code=303)


@router.post('/review')
def review(pool_id: int = Form(...), job_id: int = Form(...), order: str = Form(...),
           original_provider: str = Form(...), action: str = Form(...), provider: str = Form(''),
           service: str = Form(''), quantity: int = Form(0), csrf_token: str = Form('')):
    csrf(csrf_token)
    try:
        pool.review_account(pool_id, job_id, order, original_provider, action, provider, service.strip(), quantity)
    except ValueError as exc:
        code = str(exc) if str(exc) in REVIEW_ERRORS else 'tp_save_failed'
        return RedirectResponse('/twitch/?error='+code, status_code=303)
    except Exception:
        return RedirectResponse('/twitch/?error=tp_save_failed', status_code=303)
    return RedirectResponse('/twitch/?saved=true', status_code=303)


@router.post('/remove-ready')
def remove_ready(pool_id: int = Form(...), account_id: list[int] = Form(...), csrf_token: str = Form('')):
    csrf(csrf_token)
    try:
        pool.request_removals(pool_id, account_id)
    except ValueError as exc:
        code = str(exc) if str(exc) in REVIEW_ERRORS else 'tp_save_failed'
        return RedirectResponse('/twitch/?error='+code, status_code=303)
    except Exception:
        return RedirectResponse('/twitch/?error=tp_save_failed', status_code=303)
    return RedirectResponse(f'/twitch/?removal=queued#ready-{pool_id}', status_code=303)
