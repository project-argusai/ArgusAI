"""
UniFi Protect Controller CRUD API endpoints

Provides REST API for Protect controller configuration management:
- POST /protect/controllers - Add new controller
- GET /protect/controllers - List all controllers
- GET /protect/controllers/{id} - Get single controller
- PUT /protect/controllers/{id} - Update controller
- DELETE /protect/controllers/{id} - Delete controller
- POST /protect/controllers/test - Test connection with new credentials (Story P2-1.2)
- POST /protect/controllers/{id}/test - Test connection with existing controller (Story P2-1.2)
- POST /protect/controllers/{id}/connect - Connect to controller (Story P2-1.4)
- POST /protect/controllers/{id}/disconnect - Disconnect from controller (Story P2-1.4)
- GET /protect/controllers/{id}/cameras - Discover cameras from controller (Story P2-2.1)
- POST /protect/controllers/{id}/cameras/{camera_id}/enable - Enable camera for AI (Story P2-2.2)
- POST /protect/controllers/{id}/cameras/{camera_id}/disable - Disable camera for AI (Story P2-2.2)
- PUT /protect/controllers/{id}/cameras/{camera_id}/filters - Update camera filters (Story P2-2.3)

Response Format:
    All Protect API endpoints return wrapped responses with metadata:
    {
        "data": { model or array of models },
        "meta": {
            "request_id": "uuid",
            "timestamp": "ISO 8601 datetime",
            "count": number (optional, for lists)
        }
    }

    This differs from other ArgusAI APIs which return models directly.
    The wrapped format provides request tracking and pagination metadata
    for the more complex Protect integration scenarios.
"""
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from typing import List
import logging
import uuid
from datetime import datetime, timezone

from app.core.database import get_db
from app.models.protect_controller import ProtectController
from app.models.camera import Camera
from app.schemas.protect import (
    ProtectControllerCreate,
    ProtectControllerUpdate,
    ProtectControllerResponse,
    ProtectControllerSingleResponse,
    ProtectControllerListResponse,
    ProtectControllerDeleteResponse,
    ProtectControllerTest,
    ProtectTestResultData,
    ProtectTestResponse,
    ProtectConnectionStatusData,
    ProtectConnectionResponse,
    ProtectDiscoveredCamera,
    ProtectCameraDiscoveryMeta,
    ProtectCamerasResponse,
    ProtectCameraEnableRequest,
    ProtectCameraEnableData,
    ProtectCameraEnableResponse,
    ProtectCameraDisableData,
    ProtectCameraDisableResponse,
    ProtectCameraFiltersRequest,
    ProtectCameraFiltersData,
    ProtectCameraFiltersResponse,
    ProtectCameraStreamConfigRequest,
    ProtectCameraStreamConfigData,
    ProtectCameraStreamConfigResponse,
    MetaResponse,
    TestClipDownloadRequest,
    TestClipDownloadResponse,
)
from app.services.protect_service import ProtectService
from app.services.service_container import container
from app.services.protect_stream_manager import get_protect_stream_manager  # #691 Phase 3 PR2
from app.services.stream_config import (  # #691 Phase 3
    parse_stream_config,
    resolve_stream_config,
    serialize_stream_config,
)
from pathlib import Path
from typing import Optional

from app.core.permissions import require_admin

_REQUIRE_ADMIN = [Depends(require_admin())]

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/protect", tags=["protect"])


def create_meta(count: int = None) -> MetaResponse:
    """Create a standard meta response object"""
    return MetaResponse(
        request_id=str(uuid.uuid4()),
        timestamp=datetime.now(timezone.utc),
        count=count
    )


@router.post("/controllers", response_model=ProtectControllerSingleResponse, status_code=status.HTTP_201_CREATED, dependencies=_REQUIRE_ADMIN)
async def create_controller(
    controller_data: ProtectControllerCreate,
    db: Session = Depends(get_db)
):
    """
    Add a new UniFi Protect controller

    Args:
        controller_data: Controller configuration from request body
        db: Database session

    Returns:
        Created controller object with { data, meta } format

    Raises:
        409: Controller with same name already exists
    """
    try:
        # Check for duplicate name
        existing = db.query(ProtectController).filter(ProtectController.name == controller_data.name).first()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Controller with name '{controller_data.name}' already exists"
            )

        # Create controller model (password will be auto-encrypted by model)
        controller = ProtectController(
            name=controller_data.name,
            host=controller_data.host,
            port=controller_data.port,
            username=controller_data.username,
            password=controller_data.password,
            verify_ssl=controller_data.verify_ssl,
        )

        # Save to database
        db.add(controller)
        db.commit()
        db.refresh(controller)

        logger.info(f"Protect controller created: {controller.id} ({controller.name})")

        # Auto-connect to the controller after creation
        # This enables immediate camera discovery without manual connect step
        protect_service = ProtectService()  # @singleton pattern (#450)
        try:
            await protect_service.connect(controller)
            logger.info(f"Auto-connected to controller {controller.id} after creation")
        except Exception as e:
            # Log but don't fail the create - controller is saved, user can manually connect
            logger.warning(f"Auto-connect failed for controller {controller.id}: {e}")

        # Refresh to get updated connection status
        db.refresh(controller)

        return ProtectControllerSingleResponse(
            data=ProtectControllerResponse.model_validate(controller),
            meta=create_meta()
        )

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to create controller: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create controller"
        )


@router.get("/controllers", response_model=ProtectControllerListResponse)
def list_controllers(db: Session = Depends(get_db)):
    """
    List all UniFi Protect controllers

    Returns:
        List of all controllers with { data, meta } format
    """
    try:
        controllers = db.query(ProtectController).order_by(ProtectController.created_at.desc()).all()

        return ProtectControllerListResponse(
            data=[ProtectControllerResponse.model_validate(c) for c in controllers],
            meta=create_meta(count=len(controllers))
        )

    except Exception as e:
        logger.error(f"Failed to list controllers: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve controllers"
        )


@router.get("/controllers/{controller_id}", response_model=ProtectControllerSingleResponse)
def get_controller(controller_id: str, db: Session = Depends(get_db)):
    """
    Get a single UniFi Protect controller by ID

    Args:
        controller_id: Controller UUID
        db: Database session

    Returns:
        Controller object with { data, meta } format

    Raises:
        404: Controller not found
    """
    try:
        controller = db.query(ProtectController).filter(ProtectController.id == controller_id).first()

        if not controller:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Controller with id '{controller_id}' not found"
            )

        return ProtectControllerSingleResponse(
            data=ProtectControllerResponse.model_validate(controller),
            meta=create_meta()
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get controller {controller_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve controller"
        )


@router.put("/controllers/{controller_id}", response_model=ProtectControllerSingleResponse, dependencies=_REQUIRE_ADMIN)
async def update_controller(
    controller_id: str,
    controller_data: ProtectControllerUpdate,
    db: Session = Depends(get_db)
):
    """
    Update an existing UniFi Protect controller (Story P2-1.5)

    Supports partial updates - only provided fields are modified.
    If connection-related fields change (host, port, username, password, verify_ssl),
    the WebSocket connection is automatically reconnected.

    Args:
        controller_id: Controller UUID
        controller_data: Partial controller data to update (all fields optional)
        db: Database session

    Returns:
        Updated controller object with { data, meta } format

    Raises:
        404: Controller not found
        409: New name conflicts with existing controller
    """
    try:
        controller = db.query(ProtectController).filter(ProtectController.id == controller_id).first()

        if not controller:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Controller with id '{controller_id}' not found"
            )

        # Check for name conflict if name is being updated
        if controller_data.name and controller_data.name != controller.name:
            existing = db.query(ProtectController).filter(
                ProtectController.name == controller_data.name,
                ProtectController.id != controller_id
            ).first()
            if existing:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Controller with name '{controller_data.name}' already exists"
                )

        # Track if reconnection needed (connection-related fields changed)
        connection_fields = {"host", "port", "username", "password", "verify_ssl"}
        needs_reconnect = False
        was_connected = controller.is_connected

        # Update only provided fields (exclude_unset=True means None fields not in request are ignored)
        update_data = controller_data.model_dump(exclude_unset=True)
        for field, value in update_data.items():
            # Check if this is a connection field that changed
            if field in connection_fields:
                current_value = getattr(controller, field)
                # For password, we need special handling since stored value is encrypted
                if field == "password":
                    # Password is provided - always trigger reconnect
                    needs_reconnect = True
                elif current_value != value:
                    needs_reconnect = True
            setattr(controller, field, value)

        db.commit()
        db.refresh(controller)

        logger.info(f"Protect controller updated: {controller.id} ({controller.name})")

        # Reconnect if connection-related fields changed and was previously connected
        if needs_reconnect and was_connected:
            logger.info(f"Connection fields changed, reconnecting controller {controller_id}")
            protect_service = container.protect_service
            try:
                await protect_service.disconnect(controller_id)
                await protect_service.connect(controller)
            except Exception as e:
                logger.error(f"Failed to reconnect controller {controller_id}: {e}")
                # Update succeeded, but reconnect failed - don't fail the request
                # The connection status will reflect the error

        return ProtectControllerSingleResponse(
            data=ProtectControllerResponse.model_validate(controller),
            meta=create_meta()
        )

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to update controller {controller_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update controller"
        )


@router.delete("/controllers/{controller_id}", response_model=ProtectControllerDeleteResponse, dependencies=_REQUIRE_ADMIN)
async def delete_controller(controller_id: str, db: Session = Depends(get_db)):
    """
    Delete a UniFi Protect controller (Story P2-1.5)

    This will:
    1. Disconnect the WebSocket connection
    2. Disassociate Protect cameras (sets protect_controller_id = NULL)
    3. Delete the controller record

    Note: Cameras are disassociated rather than deleted to preserve historical events,
    as Event.camera_id has a NOT NULL constraint with CASCADE delete.

    Args:
        controller_id: Controller UUID
        db: Database session

    Returns:
        Delete confirmation with { data: { deleted: true }, meta } format

    Raises:
        404: Controller not found
    """
    try:
        controller = db.query(ProtectController).filter(ProtectController.id == controller_id).first()

        if not controller:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Controller with id '{controller_id}' not found"
            )

        controller_name = controller.name

        # Step 1: Disconnect WebSocket first
        protect_service = container.protect_service
        try:
            await protect_service.disconnect(controller_id)
            logger.info(f"Disconnected controller {controller_id} before deletion")
        except Exception as e:
            logger.warning(f"Failed to disconnect controller {controller_id}: {e}")
            # Continue with deletion even if disconnect fails

        # Step 2: Disassociate cameras from this controller
        # Note: We disassociate rather than delete to preserve historical events
        # (Event.camera_id is NOT NULL with CASCADE delete)
        camera_count = db.query(Camera).filter(
            Camera.protect_controller_id == controller_id
        ).update(
            {Camera.protect_controller_id: None},
            synchronize_session='fetch'
        )
        if camera_count > 0:
            logger.info(f"Disassociated {camera_count} cameras from controller {controller_id}")

        # Step 3: Delete the controller
        db.delete(controller)
        db.commit()

        logger.info(f"Protect controller deleted: {controller_id} ({controller_name})")

        return ProtectControllerDeleteResponse(
            data={"deleted": True},
            meta=create_meta()
        )

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to delete controller {controller_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete controller"
        )


# Story P2-1.2: Connection Test Endpoints

@router.post("/controllers/test", response_model=ProtectTestResponse, dependencies=_REQUIRE_ADMIN)
async def test_controller_connection(test_data: ProtectControllerTest):
    """
    Test connection to a UniFi Protect controller with provided credentials.

    This endpoint does NOT save any data - it's a test-only operation.
    Use this before saving a new controller to verify connectivity.

    Args:
        test_data: Connection parameters (host, port, username, password, verify_ssl)

    Returns:
        Test result with success status, message, firmware_version (on success),
        and camera_count (on success) in { data, meta } format.

    Status Codes:
        200: Test completed (check data.success for result)
        401: Authentication failed
        502: SSL certificate error
        503: Host unreachable
        504: Connection timed out
    """
    protect_service = container.protect_service

    result = await protect_service.test_connection(
        host=test_data.host,
        port=test_data.port,
        username=test_data.username,
        password=test_data.password,
        verify_ssl=test_data.verify_ssl
    )

    # Map error types to HTTP status codes
    if not result.success:
        if result.error_type == "auth_error":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=result.message
            )
        elif result.error_type == "ssl_error":
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=result.message
            )
        elif result.error_type == "connection_error":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=result.message
            )
        elif result.error_type == "timeout":
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail=result.message
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=result.message
            )

    return ProtectTestResponse(
        data=ProtectTestResultData(
            success=result.success,
            message=result.message,
            firmware_version=result.firmware_version,
            camera_count=result.camera_count
        ),
        meta=create_meta()
    )


@router.post("/controllers/{controller_id}/test", response_model=ProtectTestResponse, dependencies=_REQUIRE_ADMIN)
async def test_existing_controller(controller_id: str, db: Session = Depends(get_db)):
    """
    Test connection to an existing UniFi Protect controller using stored credentials.

    This endpoint retrieves the controller from the database, decrypts the
    stored password, and tests the connection.

    Args:
        controller_id: Controller UUID
        db: Database session

    Returns:
        Test result with success status, message, firmware_version (on success),
        and camera_count (on success) in { data, meta } format.

    Raises:
        404: Controller not found
        401: Authentication failed
        502: SSL certificate error
        503: Host unreachable
        504: Connection timed out
    """
    # Load controller from database
    controller = db.query(ProtectController).filter(ProtectController.id == controller_id).first()

    if not controller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Controller with id '{controller_id}' not found"
        )

    # Get decrypted password
    try:
        password = controller.get_decrypted_password()
    except Exception as e:
        logger.error(f"Failed to decrypt password for controller {controller_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to decrypt controller credentials"
        )

    protect_service = container.protect_service

    result = await protect_service.test_connection(
        host=controller.host,
        port=controller.port,
        username=controller.username,
        password=password,
        verify_ssl=controller.verify_ssl
    )

    # Map error types to HTTP status codes
    if not result.success:
        if result.error_type == "auth_error":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=result.message
            )
        elif result.error_type == "ssl_error":
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=result.message
            )
        elif result.error_type == "connection_error":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=result.message
            )
        elif result.error_type == "timeout":
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail=result.message
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=result.message
            )

    return ProtectTestResponse(
        data=ProtectTestResultData(
            success=result.success,
            message=result.message,
            firmware_version=result.firmware_version,
            camera_count=result.camera_count
        ),
        meta=create_meta()
    )


# Story P2-1.4: Connection Management Endpoints

@router.post("/controllers/{controller_id}/connect", response_model=ProtectConnectionResponse, dependencies=_REQUIRE_ADMIN)
async def connect_controller(controller_id: str, db: Session = Depends(get_db)):
    """
    Connect to a UniFi Protect controller (AC10).

    Establishes a persistent WebSocket connection to the controller and
    starts a background listener for real-time events.

    Args:
        controller_id: Controller UUID
        db: Database session

    Returns:
        Connection status with { data: { controller_id, status }, meta } format.

    Raises:
        404: Controller not found
        503: Connection failed (unreachable, auth error, SSL error)
    """
    # Load controller from database
    controller = db.query(ProtectController).filter(ProtectController.id == controller_id).first()

    if not controller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Controller with id '{controller_id}' not found"
        )

    protect_service = container.protect_service

    try:
        success = await protect_service.connect(controller)

        if not success:
            # Connection failed - get error from database
            db.refresh(controller)
            error_msg = controller.last_error or "Connection failed"

            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=error_msg
            )

        return ProtectConnectionResponse(
            data=ProtectConnectionStatusData(
                controller_id=controller_id,
                status="connected",
                error=None
            ),
            meta=create_meta()
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to connect controller {controller_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Connection failed: {type(e).__name__}"
        )


@router.post("/controllers/{controller_id}/disconnect", response_model=ProtectConnectionResponse, dependencies=_REQUIRE_ADMIN)
async def disconnect_controller(controller_id: str, db: Session = Depends(get_db)):
    """
    Disconnect from a UniFi Protect controller (AC10).

    Closes the WebSocket connection and cancels the background listener task.

    Args:
        controller_id: Controller UUID
        db: Database session

    Returns:
        Disconnection status with { data: { controller_id, status }, meta } format.

    Raises:
        404: Controller not found
    """
    # Verify controller exists
    controller = db.query(ProtectController).filter(ProtectController.id == controller_id).first()

    if not controller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Controller with id '{controller_id}' not found"
        )

    protect_service = container.protect_service

    try:
        await protect_service.disconnect(controller_id)

        return ProtectConnectionResponse(
            data=ProtectConnectionStatusData(
                controller_id=controller_id,
                status="disconnected",
                error=None
            ),
            meta=create_meta()
        )

    except Exception as e:
        logger.error(f"Failed to disconnect controller {controller_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Disconnect failed: {type(e).__name__}"
        )


# Story P2-2.1: Camera Discovery Endpoint

@router.get("/controllers/{controller_id}/cameras", response_model=ProtectCamerasResponse)
async def discover_cameras(
    controller_id: str,
    force_refresh: bool = False,
    db: Session = Depends(get_db)
):
    """
    Discover cameras from a connected UniFi Protect controller (Story P2-2.1).

    Returns a list of all cameras available on the specified controller,
    including metadata like type, model, online status, and smart detection
    capabilities. Results are cached for 60 seconds.

    Args:
        controller_id: Controller UUID
        force_refresh: If True, bypass cache and fetch fresh data
        db: Database session (for cross-referencing enabled cameras)

    Returns:
        Camera list with { data: [...], meta } format where meta includes:
        - count: Number of cameras discovered
        - controller_id: The queried controller ID
        - cached: Whether results came from cache
        - cached_at: Cache timestamp (if cached)
        - warning: Warning message if any issues occurred

    Note:
        - Results are NOT auto-saved to cameras table (AC3)
        - is_enabled_for_ai is true for cameras already in the cameras table
        - Cache TTL is 60 seconds (AC4)
        - On discovery failure, cached results returned if available (AC8)

    Raises:
        404: Controller not found
        503: Controller not connected and no cached results available
    """
    # Verify controller exists
    controller = db.query(ProtectController).filter(ProtectController.id == controller_id).first()

    if not controller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Controller with id '{controller_id}' not found"
        )

    logger.info(
        f"Camera discovery requested for controller {controller_id}",
        extra={
            "event_type": "protect_camera_discovery_api_start",
            "controller_id": controller_id,
            "force_refresh": force_refresh
        }
    )

    protect_service = container.protect_service

    # Discover cameras using the service
    result = await protect_service.discover_cameras(controller_id, force_refresh=force_refresh)

    # Cross-reference with cameras table to set is_enabled_for_ai, smart_detection_types, and is_new
    # Story P2-2.3: Also include configured filters for enabled cameras
    # Story P2-2.4 AC11: Mark cameras as "new" if they've never been in our database
    import json as json_lib

    enabled_cameras_map = {}  # protect_camera_id -> Camera record
    known_camera_ids = set()  # All protect_camera_ids we've ever seen (enabled or not)

    if result.cameras:
        # Query cameras table for existing Protect cameras linked to this controller
        # First get enabled cameras for filters
        existing_cameras = db.query(Camera).filter(
            Camera.protect_controller_id == controller_id,
            Camera.protect_camera_id.isnot(None),
            Camera.is_enabled == True
        ).all()
        enabled_cameras_map = {c.protect_camera_id: c for c in existing_cameras}

        # Query ALL cameras that have ever been added for this controller (AC11)
        # This includes both enabled and disabled cameras to determine "is_new"
        all_known_cameras = db.query(Camera.protect_camera_id).filter(
            Camera.protect_controller_id == controller_id,
            Camera.protect_camera_id.isnot(None)
        ).all()
        known_camera_ids = {c.protect_camera_id for c in all_known_cameras}

        logger.debug(
            f"Found {len(enabled_cameras_map)} enabled cameras, {len(known_camera_ids)} known cameras for controller {controller_id}",
            extra={
                "event_type": "protect_camera_discovery_cross_reference",
                "controller_id": controller_id,
                "enabled_count": len(enabled_cameras_map),
                "known_count": len(known_camera_ids)
            }
        )

    # Transform to response schema with is_enabled_for_ai, smart_detection_types, and is_new set
    response_cameras = []
    for camera in result.cameras:
        # Set is_enabled_for_ai based on cross-reference (AC7)
        camera_record = enabled_cameras_map.get(camera.protect_camera_id)
        is_enabled = camera_record is not None

        # Story P2-2.3: Include smart_detection_types for enabled cameras
        smart_detection_types = None
        if camera_record and camera_record.smart_detection_types:
            try:
                smart_detection_types = json_lib.loads(camera_record.smart_detection_types)
            except (json_lib.JSONDecodeError, TypeError):
                smart_detection_types = None

        # Story P2-2.4 AC11: Mark as "new" if never been in database
        is_new = camera.protect_camera_id not in known_camera_ids

        # Story P3-3.3: Include camera_id and analysis_mode for enabled cameras
        camera_id = str(camera_record.id) if camera_record else None
        analysis_mode = camera_record.analysis_mode if camera_record else None
        stream_config = parse_stream_config(camera_record.stream_config) if camera_record else None

        response_cameras.append(ProtectDiscoveredCamera(
            protect_camera_id=camera.protect_camera_id,
            name=camera.name,
            type=camera.type,
            model=camera.model,
            is_online=camera.is_online,
            is_doorbell=camera.is_doorbell,
            is_enabled_for_ai=is_enabled,
            smart_detection_capabilities=camera.smart_detection_capabilities,
            smart_detection_types=smart_detection_types,
            is_new=is_new,
            camera_id=camera_id,
            analysis_mode=analysis_mode,
            stream_config=stream_config,
        ))

    # Check if we should return 503 (no cameras and no cache due to not connected)
    if not result.cameras and result.warning and "not connected" in result.warning.lower():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=result.warning
        )

    # Build response with meta (AC6)
    response = ProtectCamerasResponse(
        data=response_cameras,
        meta=ProtectCameraDiscoveryMeta(
            count=len(response_cameras),
            controller_id=controller_id,
            cached=result.cached,
            cached_at=result.cached_at,
            warning=result.warning
        )
    )

    logger.info(
        f"Camera discovery completed for controller {controller_id}",
        extra={
            "event_type": "protect_camera_discovery_api_complete",
            "controller_id": controller_id,
            "camera_count": len(response_cameras),
            "cached": result.cached,
            "has_warning": result.warning is not None
        }
    )

    return response


# Story P2-2.2: Camera Enable/Disable Endpoints

@router.post(
    "/controllers/{controller_id}/cameras/{camera_id}/enable",
    response_model=ProtectCameraEnableResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=_REQUIRE_ADMIN)
async def enable_camera(
    controller_id: str,
    camera_id: str,
    request: ProtectCameraEnableRequest = None,
    db: Session = Depends(get_db)
):
    """
    Enable a discovered camera for AI analysis (Story P2-2.2, AC6)

    Creates a camera record in the database with source_type='protect'.
    If the camera already exists, updates it to enabled.

    Args:
        controller_id: The controller UUID
        camera_id: The Protect camera ID (protect_camera_id)
        request: Optional request body with name override and smart detection types
        db: Database session

    Returns:
        ProtectCameraEnableResponse with camera data and meta

    Raises:
        404: Controller not found
        400: Camera not found in discovered cameras
    """
    # Default request if none provided
    if request is None:
        request = ProtectCameraEnableRequest()

    logger.info(
        f"Enabling camera {camera_id} for controller {controller_id}",
        extra={
            "event_type": "protect_camera_enable_start",
            "controller_id": controller_id,
            "protect_camera_id": camera_id
        }
    )

    # Verify controller exists
    controller = db.query(ProtectController).filter(ProtectController.id == controller_id).first()
    if not controller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Controller with id '{controller_id}' not found"
        )

    # Get discovered cameras to validate camera_id and get camera info
    protect_service = container.protect_service
    discovery_result = await protect_service.discover_cameras(controller_id)

    # Find the camera in discovered list
    discovered_camera = None
    for cam in discovery_result.cameras:
        if cam.protect_camera_id == camera_id:
            discovered_camera = cam
            break

    if not discovered_camera:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Camera with id '{camera_id}' not found in discovered cameras"
        )

    # Check if camera already exists in database
    existing_camera = db.query(Camera).filter(
        Camera.protect_controller_id == controller_id,
        Camera.protect_camera_id == camera_id
    ).first()

    import json

    if existing_camera:
        # Update existing camera to enabled
        existing_camera.is_enabled = True
        existing_camera.smart_detection_types = json.dumps(request.smart_detection_types)
        if request.name:
            existing_camera.name = request.name
        db.commit()
        db.refresh(existing_camera)
        camera_record = existing_camera

        logger.info(
            f"Updated existing camera {camera_id} to enabled",
            extra={
                "event_type": "protect_camera_enable_updated",
                "controller_id": controller_id,
                "protect_camera_id": camera_id,
                "camera_id": existing_camera.id
            }
        )
    else:
        # Create new camera record (AC6)
        # Phase 3: Protect cameras default to 'multi_frame' analysis mode for balanced quality/cost
        camera_name = request.name or discovered_camera.name
        camera_record = Camera(
            name=camera_name,
            type='rtsp',  # Required field - Protect cameras are effectively RTSP
            source_type='protect',
            protect_controller_id=controller_id,
            protect_camera_id=camera_id,
            protect_camera_type=discovered_camera.type,
            is_doorbell=discovered_camera.is_doorbell,
            smart_detection_types=json.dumps(request.smart_detection_types),
            is_enabled=True,
            motion_enabled=True,  # Default to motion enabled
            analysis_mode='multi_frame',  # Phase 3: Balanced default for Protect cameras
        )
        db.add(camera_record)
        db.commit()
        db.refresh(camera_record)

        logger.info(
            f"Created new camera record for {camera_id}",
            extra={
                "event_type": "protect_camera_enable_created",
                "controller_id": controller_id,
                "protect_camera_id": camera_id,
                "camera_id": camera_record.id
            }
        )

    # Clear discovery cache to reflect new is_enabled_for_ai state
    protect_service.clear_camera_cache(controller_id)

    # Build response
    return ProtectCameraEnableResponse(
        data=ProtectCameraEnableData(
            camera_id=camera_record.id,
            protect_camera_id=camera_id,
            name=camera_record.name,
            is_enabled_for_ai=True,
            smart_detection_types=request.smart_detection_types
        ),
        meta=create_meta()
    )


@router.post(
    "/controllers/{controller_id}/cameras/{camera_id}/disable",
    response_model=ProtectCameraDisableResponse,
    dependencies=_REQUIRE_ADMIN)
async def disable_camera(
    controller_id: str,
    camera_id: str,
    db: Session = Depends(get_db)
):
    """
    Disable a camera from AI analysis (Story P2-2.2, AC7)

    Sets the camera record to disabled without deleting it.
    This preserves settings for future re-enabling.

    Args:
        controller_id: The controller UUID
        camera_id: The Protect camera ID (protect_camera_id)
        db: Database session

    Returns:
        ProtectCameraDisableResponse with camera data and meta

    Raises:
        404: Controller or camera not found
    """
    logger.info(
        f"Disabling camera {camera_id} for controller {controller_id}",
        extra={
            "event_type": "protect_camera_disable_start",
            "controller_id": controller_id,
            "protect_camera_id": camera_id
        }
    )

    # Verify controller exists
    controller = db.query(ProtectController).filter(ProtectController.id == controller_id).first()
    if not controller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Controller with id '{controller_id}' not found"
        )

    # Find camera in database
    camera = db.query(Camera).filter(
        Camera.protect_controller_id == controller_id,
        Camera.protect_camera_id == camera_id
    ).first()

    if not camera:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Camera with id '{camera_id}' not found or not enabled"
        )

    # Disable camera (AC7 - keep record, just mark disabled)
    camera.is_enabled = False
    db.commit()

    logger.info(
        f"Disabled camera {camera_id}",
        extra={
            "event_type": "protect_camera_disable_complete",
            "controller_id": controller_id,
            "protect_camera_id": camera_id,
            "camera_id": camera.id
        }
    )

    # Clear discovery cache to reflect new is_enabled_for_ai state
    protect_service = container.protect_service
    protect_service.clear_camera_cache(controller_id)

    # Build response
    return ProtectCameraDisableResponse(
        data=ProtectCameraDisableData(
            protect_camera_id=camera_id,
            is_enabled_for_ai=False
        ),
        meta=create_meta()
    )


@router.put(
    "/controllers/{controller_id}/cameras/{camera_id}/filters",
    response_model=ProtectCameraFiltersResponse,
    dependencies=_REQUIRE_ADMIN)
async def update_camera_filters(
    controller_id: str,
    camera_id: str,
    request: ProtectCameraFiltersRequest,
    db: Session = Depends(get_db)
):
    """
    Update camera event type filters (Story P2-2.3, AC6, AC7)

    Updates the smart_detection_types for an enabled camera.
    Settings persist across app restarts.

    Args:
        controller_id: The controller UUID
        camera_id: The Protect camera ID (protect_camera_id)
        request: The filter configuration
        db: Database session

    Returns:
        ProtectCameraFiltersResponse with updated camera data and meta

    Raises:
        404: Controller or camera not found
        422: Invalid filter types
    """
    logger.info(
        f"Updating filters for camera {camera_id} on controller {controller_id}",
        extra={
            "event_type": "protect_camera_filters_update_start",
            "controller_id": controller_id,
            "protect_camera_id": camera_id,
            "filters": request.smart_detection_types
        }
    )

    # Verify controller exists
    controller = db.query(ProtectController).filter(ProtectController.id == controller_id).first()
    if not controller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Controller with id '{controller_id}' not found"
        )

    # Find camera in database
    camera = db.query(Camera).filter(
        Camera.protect_controller_id == controller_id,
        Camera.protect_camera_id == camera_id
    ).first()

    if not camera:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Camera with id '{camera_id}' not found or not enabled"
        )

    # Update smart_detection_types (AC6 - persist in database)
    import json
    camera.smart_detection_types = json.dumps(request.smart_detection_types)
    db.commit()
    db.refresh(camera)

    logger.info(
        f"Updated filters for camera {camera_id}",
        extra={
            "event_type": "protect_camera_filters_update_complete",
            "controller_id": controller_id,
            "protect_camera_id": camera_id,
            "camera_id": camera.id,
            "smart_detection_types": request.smart_detection_types
        }
    )

    # Clear discovery cache to reflect updated filters
    protect_service = container.protect_service
    protect_service.clear_camera_cache(controller_id)

    # Build response (AC7)
    return ProtectCameraFiltersResponse(
        data=ProtectCameraFiltersData(
            protect_camera_id=camera_id,
            name=camera.name,
            smart_detection_types=request.smart_detection_types,
            is_enabled_for_ai=camera.is_enabled
        ),
        meta=create_meta()
    )


# #691 Phase 3: Per-camera Protect stream configuration

def _get_enabled_protect_camera(db: Session, controller_id: str, camera_id: str) -> Camera:
    controller = db.query(ProtectController).filter(ProtectController.id == controller_id).first()
    if not controller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Controller with id '{controller_id}' not found"
        )
    camera = db.query(Camera).filter(
        Camera.protect_controller_id == controller_id,
        Camera.protect_camera_id == camera_id
    ).first()
    if not camera:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Camera with id '{camera_id}' not found or not enabled"
        )
    return camera


def _stream_config_response(db: Session, camera: Camera, protect_camera_id: str) -> ProtectCameraStreamConfigResponse:
    return ProtectCameraStreamConfigResponse(
        data=ProtectCameraStreamConfigData(
            camera_id=str(camera.id),
            protect_camera_id=protect_camera_id,
            name=camera.name,
            stream_config=parse_stream_config(camera.stream_config),
            effective_stream_config=resolve_stream_config(camera, db=db),
        ),
        meta=create_meta()
    )


@router.get(
    "/controllers/{controller_id}/cameras/{camera_id}/stream-config",
    response_model=ProtectCameraStreamConfigResponse)
async def get_camera_stream_config(
    controller_id: str,
    camera_id: str,
    db: Session = Depends(get_db)
):
    """
    Stored stream override and resolved stream configuration for an enabled
    Protect camera (#691 Phase 3). ``camera_id`` is the Protect camera ID.

    Raises:
        404: Controller or camera not found
    """
    camera = _get_enabled_protect_camera(db, controller_id, camera_id)
    return _stream_config_response(db, camera, camera_id)


@router.put(
    "/controllers/{controller_id}/cameras/{camera_id}/stream-config",
    response_model=ProtectCameraStreamConfigResponse,
    dependencies=_REQUIRE_ADMIN)
async def update_camera_stream_config(
    controller_id: str,
    camera_id: str,
    request: ProtectCameraStreamConfigRequest,
    db: Session = Depends(get_db)
):
    """
    Replace the per-camera stream override for an enabled Protect camera
    (#691 Phase 3). ``null`` or ``{}`` clears it (inherit global defaults).

    Capture never restarts. When PROTECT_STREAM_ENABLED is true the Protect
    stream manager reconciles this camera's readers shortly after the update.

    Raises:
        404: Controller or camera not found
        422: Unknown field or value out of range
    """
    camera = _get_enabled_protect_camera(db, controller_id, camera_id)
    camera.stream_config = serialize_stream_config(request.stream_config)
    db.commit()
    db.refresh(camera)

    logger.info(
        "Updated stream config for Protect camera",
        extra={
            "event_type": "protect_camera_stream_config_update",
            "controller_id": controller_id,
            "camera_id": camera.id,
            "overridden_fields": sorted(request.stream_config.overrides()) if request.stream_config else [],
        }
    )

    container.protect_service.clear_camera_cache(controller_id)
    # #691 Phase 3 PR2: reconcile only this camera's stream readers (no-op
    # while PROTECT_STREAM_ENABLED is false).
    get_protect_stream_manager().request_reconcile(str(camera.id))
    return _stream_config_response(db, camera, camera_id)


# Story P3-1.5: Test Clip Download Endpoint

def _get_video_duration(clip_path: Path) -> Optional[float]:
    """
    Extract video duration from a clip file using PyAV.

    Args:
        clip_path: Path to the video file

    Returns:
        Duration in seconds, or None if extraction fails
    """
    try:
        import av
        with av.open(str(clip_path)) as container:
            # Get duration from container (in AV_TIME_BASE units)
            if container.duration is not None:
                # container.duration is in microseconds (AV_TIME_BASE = 1,000,000)
                return container.duration / 1_000_000.0
            # Fallback: try to get from first video stream
            if container.streams.video:
                stream = container.streams.video[0]
                if stream.duration is not None and stream.time_base is not None:
                    return float(stream.duration * stream.time_base)
        return None
    except Exception as e:
        logger.warning(
            f"Failed to extract video duration from {clip_path}: {e}",
            extra={
                "event_type": "protect_test_clip_duration_error",
                "clip_path": str(clip_path),
                "error": str(e)
            }
        )
        return None


@router.post("/test-clip-download", response_model=TestClipDownloadResponse, dependencies=_REQUIRE_ADMIN)
async def test_clip_download(
    request: TestClipDownloadRequest,
    db: Session = Depends(get_db)
):
    """
    Test clip download from a UniFi Protect camera (Story P3-1.5).

    This endpoint is for development/testing purposes only. It:
    1. Validates the camera exists and is a Protect camera
    2. Attempts to download a clip for the specified time range
    3. Returns file size and duration on success
    4. Always cleans up the test clip after returning

    Note: Returns HTTP 200 for all outcomes - check 'success' field for result.
    This allows testing without triggering error handlers.

    Args:
        request: Camera ID and time range for clip download
        db: Database session

    Returns:
        TestClipDownloadResponse with success status and metadata or error
    """
    logger.info(
        f"Test clip download requested for camera {request.camera_id}",
        extra={
            "event_type": "protect_test_clip_download_start",
            "camera_id": request.camera_id,
            "start_time": request.start_time.isoformat(),
            "end_time": request.end_time.isoformat()
        }
    )

    # Step 1: Look up camera and validate it's a Protect camera (AC3)
    camera = db.query(Camera).filter(Camera.id == request.camera_id).first()

    if not camera:
        logger.warning(
            f"Test clip download failed: camera not found",
            extra={
                "event_type": "protect_test_clip_download_camera_not_found",
                "camera_id": request.camera_id
            }
        )
        return TestClipDownloadResponse(
            success=False,
            error="Camera not found in any Protect controller"
        )

    if camera.source_type != 'protect':
        logger.warning(
            f"Test clip download failed: camera is not a Protect camera",
            extra={
                "event_type": "protect_test_clip_download_wrong_source",
                "camera_id": request.camera_id,
                "source_type": camera.source_type
            }
        )
        return TestClipDownloadResponse(
            success=False,
            error=f"Camera is not a Protect camera (source_type: {camera.source_type})"
        )

    if not camera.protect_controller_id or not camera.protect_camera_id:
        logger.warning(
            f"Test clip download failed: camera missing Protect identifiers",
            extra={
                "event_type": "protect_test_clip_download_missing_ids",
                "camera_id": request.camera_id
            }
        )
        return TestClipDownloadResponse(
            success=False,
            error="Camera not found in any Protect controller"
        )

    # Step 2: Generate test event ID and attempt download (AC1, AC2)
    test_event_id = f"test-{uuid.uuid4()}"
    clip_service = container.clip_service
    clip_path: Optional[Path] = None

    try:
        # Download clip using ClipService
        clip_path = await clip_service.download_clip(
            controller_id=camera.protect_controller_id,
            camera_id=camera.protect_camera_id,
            event_start=request.start_time,
            event_end=request.end_time,
            event_id=test_event_id
        )

        if not clip_path:
            logger.warning(
                f"Test clip download failed: ClipService returned None",
                extra={
                    "event_type": "protect_test_clip_download_failed",
                    "camera_id": request.camera_id,
                    "test_event_id": test_event_id
                }
            )
            return TestClipDownloadResponse(
                success=False,
                error="Clip download failed - controller may be unreachable or clip unavailable"
            )

        # Step 3: Get file size and duration (AC1)
        file_size = clip_path.stat().st_size
        duration = _get_video_duration(clip_path)

        logger.info(
            f"Test clip download succeeded",
            extra={
                "event_type": "protect_test_clip_download_success",
                "camera_id": request.camera_id,
                "test_event_id": test_event_id,
                "file_size_bytes": file_size,
                "duration_seconds": duration
            }
        )

        return TestClipDownloadResponse(
            success=True,
            file_size_bytes=file_size,
            duration_seconds=duration
        )

    finally:
        # Step 4: Always clean up test clip (AC4)
        if test_event_id:
            cleanup_success = clip_service.cleanup_clip(test_event_id)
            logger.debug(
                f"Test clip cleanup: {'success' if cleanup_success else 'file not found'}",
                extra={
                    "event_type": "protect_test_clip_cleanup",
                    "test_event_id": test_event_id,
                    "cleanup_success": cleanup_success
                }
            )
