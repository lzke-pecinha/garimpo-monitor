GARIMPO NA NUVEM - ENJOEI + DISCORD

O que esta versão faz:
- Remove OLX.
- Não automatiza Facebook Marketplace: não há API pública geral autorizada para pesquisa pessoal de anúncios.
- Pesquisa as 16 marcas no Enjoei.
- Limite de preço: R$ 2.000.
- Agenda GitHub Actions a cada 15 minutos.
- Envia novidades ao Discord.
- Salva seen.json no próprio repositório para evitar notificações duplicadas.
- Não precisa deixar o computador ligado.

CONFIGURAÇÃO
1. Crie uma conta no GitHub, se ainda não tiver.
2. Crie um repositório PUBLICO com o nome garimpo-monitor.
   O código ficará público; o webhook NÃO. Ele será guardado em Actions Secrets.
3. Envie todos os arquivos desta pasta para a raiz do repositório, incluindo a pasta oculta .github.
4. No GitHub, abra Settings > Secrets and variables > Actions.
5. Clique em New repository secret.
6. Nome: DISCORD_WEBHOOK_URL
7. Valor: cole a URL do webhook do Discord. Não coloque a URL em nenhum arquivo nem a compartilhe em mensagens.
8. Salve.
9. Abra Actions > Garimpo a cada 15 minutos > Run workflow para fazer o primeiro teste.
10. Veja o resultado da execução. A primeira execução cadastra anúncios atuais como vistos e não manda a lista antiga para o Discord.
11. Depois, o agendamento automático roda a cada 15 minutos (pode haver atrasos do GitHub).

IMPORTANTE
- Para minutos padrão gratuitos ilimitados do GitHub Actions, o repositório precisa ser público. Em repositório privado, há uma cota mensal de minutos.
- Não coloque o webhook em código público. Use somente o Secret acima.
- A primeira execução na nuvem começa com um histórico vazio; por isso, ela não notifica anúncios já existentes. As próximas execuções notificam os anúncios novos.
- GitHub Actions pode atrasar execuções agendadas em períodos de alta demanda.
- A OLX foi removida porque o acesso automatizado estava sendo bloqueado pelo Cloudflare.
- O Facebook Marketplace não foi incluído porque não existe uma API pública geral para pesquisar anúncios pessoais. A Meta Content Library API tem acesso restrito a pesquisadores aprovados e ambiente de pesquisa seguro.
- Este monitor depende da estrutura atual do Enjoei, que pode mudar e interromper a extração.
