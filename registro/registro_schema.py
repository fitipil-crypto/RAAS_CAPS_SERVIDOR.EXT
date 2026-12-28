"""
Schemas Pydantic para validação de registros RAAS.
"""
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field
from typing import Annotated, Optional
from datetime import datetime

# No programa cada lançamento vale 1 procedimento: o que vier na requisição é
# trocado por 1. Só vale para o que se digita; a importação do DATASUS e a
# restauração de backup usam RegistroCriar e mantêm a quantidade do arquivo.
QuantidadeUm = Annotated[int, BeforeValidator(lambda _: 1)]


class RegistroBase(BaseModel):
    service_month: str = Field(..., description="Competência YYYY-MM")
    service_date: str = Field(..., description="Data do atendimento YYYY-MM-DD")
    patient_id: str = Field(..., description="ID do paciente")
    professional_id: Optional[str] = None
    procedure_id: str = Field(..., description="ID do procedimento")
    cbo_code: Optional[str] = None
    service_type: str = Field(default="01")
    local_realizacao: str = Field(default="C")
    authorization: Optional[str] = None
    srv: str = Field(default="115")
    cls: str = Field(default="002")
    team_code: Optional[str] = None
    team_type: Optional[str] = None
    quantity: int = Field(default=1, ge=1)
    group_id: Optional[str] = Field(default=None, description="Grupo de atendimento (digitação em lote)")
    notes: Optional[str] = None


class RegistroCriar(RegistroBase):
    pass


class RegistroLancar(RegistroCriar):
    """Atendimento digitado no programa: a quantidade é sempre 1."""
    quantity: QuantidadeUm = 1


class RegistroAtualizar(BaseModel):
    service_month: Optional[str] = None
    service_date: Optional[str] = None
    patient_id: Optional[str] = None
    professional_id: Optional[str] = None
    procedure_id: Optional[str] = None
    cbo_code: Optional[str] = None
    service_type: Optional[str] = None
    local_realizacao: Optional[str] = None
    authorization: Optional[str] = None
    srv: Optional[str] = None
    cls: Optional[str] = None
    team_code: Optional[str] = None
    team_type: Optional[str] = None
    quantity: Optional[QuantidadeUm] = None
    group_id: Optional[str] = None
    notes: Optional[str] = None


class RegistroResposta(RegistroBase):
    id: str
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)
